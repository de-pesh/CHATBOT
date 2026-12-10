# Ingestion Flow

How a file goes from an admin upload → searchable chunks in the vector store.

---

## Overview

```
Admin POST /files
      │
      ├─ blob storage (raw file)
      ├─ SQL file record (status = PENDING)
      └─ queue message  ──────────────────────────────────► kb-worker
                                                                │
                                                       ingest_file() — in-process
                                                        ├─ 1. download from storage
                                                        ├─ 2. extract text
                                                        ├─ 3. validate text
                                                        ├─ 4. upload extracted text
                                                        ├─ 5. chunk
                                                        ├─ 6. embed
                                                        └─ 7. write to MongoDB
                                                                │
                                                       SQL update (kb_file_id,
                                                       extracted_text_path,
                                                       status = COMPLETED)
```

One service. No RPC.

| Process | Role |
|---|---|
| `chatbot-service` | HTTP API — receives the upload, writes SQL record, pushes queue message |
| `kb-worker` | Same image, different entry point — dequeues and runs `ingest_file()` entirely in-process |

---

## Step 1 — Upload (chatbot-service)

**Entry point:** [chatbot-service/app/api/files.py](chatbot-service/app/api/files.py) `POST /files`

1. Extension check against `ALLOWED_UPLOAD_EXTENSIONS`; size check against `MAX_UPLOAD_SIZE_MB`.
2. SHA-256 hash → duplicate check (`FIND_FILE_BY_CONTENT_HASH`). Refuses with 409 if the same bytes already exist (unless `allow_duplicate=true`).
3. Uploads raw bytes to blob storage (`FileStorageService.upload_file`).
4. Writes a SQL file record via `FileController.create_file` — `vector_store_file_id` and `extracted_text_path` are **null** at this point.
5. Stamps a version: `stamp_upload` (handles `_v3` suffix in filename, `version_label`, `effective_date`).
6. Pushes a `{"action_type": "create", "file_id": ..., "file_path": ...}` message to the queue.

---

## Step 2 — Worker picks up the job (kb-worker)

**Entry point:** [chatbot-service/app/worker/consumer.py](chatbot-service/app/worker/consumer.py) `process_message → add_file_handler`

Before doing real work, `add_file_handler`:
- Reads the current SQL row for the file.
- If the file was deleted in the meantime → skips silently (idempotent).
- Marks the file `PROCESSING`.

---

## Step 3 — Extraction, chunking, embedding, indexing (`ingest_file`)

**Entry point:** [chatbot-service/app/ingestion/job.py](chatbot-service/app/ingestion/job.py) `ingest_file()`

Everything runs in a single async function inside the worker process — no HTTP calls to another service.

### 3a. Download

Downloads the uploaded file from blob storage using `storage_service.download_file`.

### 3b. Extract text

Routes to an extractor by file extension:

| Extension | Extractor |
|---|---|
| `.pdf .docx .pptx .xlsx .html` | Docling — converts to structured Markdown |
| `.png .jpg .jpeg .webp` | Vision LLM — describes the image as Markdown |
| `.txt` | inline decode |
| `.eml .msg` | email-to-text parsers |

**See:** [chatbot-service/app/ingestion/extraction/router.py](chatbot-service/app/ingestion/extraction/router.py) — `EXTRACTORS` map and `route()`

### 3c. Validate

- Raises `ValueError` if no text was extracted (empty file, unsupported format).
- Blank-page check: if `>MAX_BLANK_PAGE_SHARE` of pages have no text, raises with a hint to enable Vision LLM.

### 3d. Upload extracted text

Writes the extracted text back to blob storage as a `.txt` or `.md` file. This path is stored in the SQL record for audit and retry resilience.

### 3e. Chunk

`make_chunker(settings)` returns either:
- **`HeadingChunker`** — splits on Markdown headings when the document has them.
- **`SlidingChunker`** — fixed-size windows with overlap (`CHUNK_SIZE`, `CHUNK_OVERLAP`).

**See:** [chatbot-service/app/ingestion/chunking/auto.py](chatbot-service/app/ingestion/chunking/auto.py)

### 3f. Embed

`embed_chunks` runs in a thread (`asyncio.to_thread`) to avoid blocking the event loop — the embedding model call is synchronous.

**See:** [chatbot-service/app/ingestion/indexing/embedder.py](chatbot-service/app/ingestion/indexing/embedder.py)

### 3g. Write to MongoDB

`write_to_vector_store` bulk-inserts chunk records into the target MongoDB collection. Each record carries:
- `textContent` — the chunk text
- `vectorContent` — the embedding vector
- `embeddingModel` — model name/dimension (for cross-model guard)
- `source_file_id` — a fresh UUID that ties these chunks to the SQL file row
- Document metadata — `file_id`, `file_name`, `language`, `is_latest`, `version_no`, …

Ensures the ANN index exists on first write.

**See:** [chatbot-service/app/ingestion/indexing/writer.py](chatbot-service/app/ingestion/indexing/writer.py)

---

## Step 4 — Write results back to SQL

Back in `add_file_handler` ([chatbot-service/app/worker/consumer.py](chatbot-service/app/worker/consumer.py)):

1. Re-reads the SQL row (could have been deleted during indexing — if so, discards the new chunks and returns).
2. Calls `UPSERT_FILE` stored procedure to write `vector_store_file_id` and `extracted_text_path` onto the SQL record.
3. Marks the file `COMPLETED`.
4. Deletes the old extracted-text blob if it exists and differs from the new one.
5. `sync_document` — elects the latest active version across all uploads of the same document and mirrors the `is_latest` flag onto all vector chunks.
6. For Arabic / mixed-language documents: triggers a background terminology extraction task.
7. Writes an audit row.

---

## Failure / retry behaviour

- A dead-letter handler marks the SQL row `FAILED` with a truncated error message.
- Each retry generates a fresh `source_file_id`. Partial chunks from failed or superseded attempts are deactivated (soft-deleted) immediately so they cannot be searched.
- The whole flow is idempotent: running it twice leaves only the most recent `source_file_id` active in the vector store.

---

## Key services (all behind interfaces and factories)

| Interface | Implementations |
|---|---|
| `FileStorageService` | Azure Blob, local disk |
| `EmbeddingService` | LiteLLM, Azure OpenAI, remote HTTP |
| `VectorStore` | MongoDB Atlas Vector Search |
| `VisionService` | LiteLLM, OpenAI, Ollama, Azure Vision, Foundry |
| `MessageQueueService` | Redis Streams, Celery |

---

## Polling file status

The upload endpoint returns immediately with `processing_status = "PENDING"`. The caller polls:

```
GET /files/{file_id}/status
```

Possible values: `PENDING`, `PROCESSING`, `COMPLETED`, `FAILED`.
