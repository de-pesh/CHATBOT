# Arabic Chatbot — Technical Flow (OpenShift Deployment)

> Prepared for technical review. All model names, parameter values, infrastructure addresses, and collection names are as configured in the live OpenShift deployment (`openshift/01-secrets.yaml` + `openshift/02-configmap.yaml`).

---

## Infrastructure Overview

| Component | Value |
|---|---|
| **API pod** | `chatbot-service` — serves HTTP, runs chat pipeline. `KB_WORKER_ENABLED=False` |
| **Worker pod** | `kb-worker` — runs ingestion only. `KB_WORKER_ENABLED=True`, entrypoint: `python -m app.worker.run` |
| **Image** | Same image for both pods: `quay-quay-registry.apps.dda-desc-az1-01.desccii.local/dda-desc/chatbot-service:<TAG>` |
| **Shared file store** | PVC `chatbot-file-store` mounted at `/mnt/filestore` on both pods. `STORAGE_TYPE=local` |
| **MSSQL** | `10.228.146.2:1444`, database `ai_test` |
| **Redis** | `10.228.146.4:6379`, db `3` |
| **MongoDB** | `10.228.146.3:27018`, database `chatbot` |
| **LiteLLM proxy** | `https://llmapi.govai.ae` → resolved via `hostAliases` to `10.231.255.253` (cluster CoreDNS does not resolve `govai.ae`) |
| **Auth** | `DISABLE_AUTH=True`, `TENANT_CONTEXT_ENABLED=True` — platform proxy injects tenant headers; `INTERNAL_API_SECRET` enforces it |

---

## Model Registry

| Role | Model | Endpoint | Notes |
|---|---|---|---|
| **Main answer model** | `glm-5.3` | `https://llmapi.govai.ae` | Writes the final answer to the user |
| **Fallback answer model** | `glm-5` | same proxy | Used when `glm-5.3` errors or times out before first token |
| **Helper model** (rewrite, rerank, translate, intent) | `glm-5.3` | same proxy | `LLM_HELPER_MODEL` is unset → same model as main |
| **Embedding model** | `qwen3-embedding-8b-mig` | `https://llmapi.govai.ae` | `EMBEDDING_TYPE=litellm`, dimension **4096** |
| **Vision / OCR model** | *none* | — | `VISION_LLM_TYPE=none` — scanned PDFs with no text layer will fail ingestion |
| **Temperature** (all LLM calls) | `0.1` | — | `LLM_AUX_REASONING_EFFORT` and `LLM_ANSWER_REASONING_EFFORT` are unset |

---

## MongoDB Collections

| Collection name | Contents |
|---|---|
| `chatbot_policies` | Active chunks — English documents |
| `chatbot_policies_ar` | Active chunks — Arabic documents |
| `chatbot_policies_mixed` | Active chunks — mixed-language documents |
| `chatbot_policies_disabled` | Deactivated English chunks |
| `chatbot_policies_ar_disabled` | Deactivated Arabic chunks |
| `chatbot_policies_mixed_disabled` | Deactivated mixed chunks |
| `chatbot_terminology_ar` | Arabic glossary terms extracted from Arabic/mixed documents |

Collection routing is set by the `document_language` field on the upload payload (`en` → `chatbot_policies`, `ar` → `chatbot_policies_ar`, `mixed` → `chatbot_policies_mixed`). **This is manually set by the uploader — there is no auto-detection.**

---

---

# Part 1: Ingestion Flow

### Step 1 — File Upload & Queue Message

1. Host application POSTs the file to the API pod's `/files` endpoint.
   - Max file size: **50 MB** (`MAX_UPLOAD_SIZE_MB=50`)
   - Accepted extensions: `.pdf .docx .doc .txt .xlsx .png .jpeg .jpg .webp .pptx .ppt .html .htm .eml .msg`
2. The API creates an SQL row in `dbo.chatbot_files` with status `PENDING`.
3. A JSON message is pushed onto the Redis queue `chatbot_queue` (db 3):
   ```json
   {
     "action_type": "CREATE",
     "file_id": "<sql_row_id>",
     "file_path": "/mnt/filestore/<tenant_path>/filename.pdf",
     "file_name": "filename.pdf",
     "mimetype": "application/pdf",
     "user_id": "<user_id>",
     "document_language": "ar",       ← manually set by uploader
     "document_key": "<doc_uuid>",    ← groups versions
     "entity_id": "...",
     "tenant_id": "..."
   }
   ```
4. The message is leased for **900 seconds** (`WORKER_LEASE_SECONDS=900`). If the kb-worker dies mid-ingest, the lease expires and any healthy worker requeues it. After **3 retries** (`CHATBOT_QUEUE_MAX_RETRIES=3`) it is moved to `chatbot_queue_dlq`.

---

### Step 2 — Worker Picks Up the Task

**Pod:** `kb-worker`

1. Worker blocks on `BRPOP chatbot_queue` with a **5 second** pop timeout (`WORKER_BRPOP_TIMEOUT=5`).
2. Reads the SQL `dbo.chatbot_files` row for `file_id` to confirm: row exists AND `is_active=True`. If deleted before processing, task is abandoned silently.
3. Sets SQL status → `PROCESSING`.
4. Determines target MongoDB collection:
   - `document_language=ar` → `chatbot_policies_ar`
   - `document_language=en` → `chatbot_policies`
   - `document_language=mixed` → `chatbot_policies_mixed`

---

### Step 3 — File Download

**Storage:** Local PVC at `/mnt/filestore` (shared between kb-worker and chatbot-service pods via `chatbot-file-store` PVC)

- File path is extracted from the queue payload.
- Full file bytes are downloaded into memory.
- If the file does not exist on the PVC → `FileNotFoundError` → task fails.

**Note:** Both pods mount the same PVC. There is no network transfer; it is a direct filesystem read.

---

### Step 4 — Text Extraction

Extractor is chosen by file extension:

| Extension | Extractor | Output format |
|---|---|---|
| `.pdf` | `pdfminer` (text layer) + Tesseract OCR fallback for scanned pages | Markdown with `# Page N` headings + `PAGE_BREAK` delimiters between pages |
| `.docx` / `.doc` | python-docx → Markdown | ATX headings (`##`, `###`) preserved |
| `.pptx` / `.ppt` | python-pptx → Markdown | Slide titles become headings |
| `.xlsx` | openpyxl → Markdown tables | Sheet names become headings |
| `.html` / `.htm` | BeautifulSoup → Markdown | |
| `.png` / `.jpeg` / `.webp` | Vision LLM — **currently NONE** (`VISION_LLM_TYPE=none`) | These files will **fail** at this step |
| `.txt` / `.eml` / `.msg` | Plain text, no structural parsing | No page breaks, no headings |

**Arabic PDF concern (critical):** `pdfminer` reads the binary text stream from the PDF. Arabic PDFs are commonly stored with glyphs in visual (display) order rather than logical (reading) order. `pdfminer` extracts in the order bytes appear in the file. For many Arabic PDFs this produces reversed words, scrambled sentences, or disconnected character fragments. This is not detectable by the extraction step — the extracted text looks non-empty and passes validation.

**Validation after extraction:**
- If extracted text is entirely whitespace → `ValueError` → ingestion fails → SQL status = `FAILED`.
- Blank page check: if more than **50%** of pages are blank (`MAX_BLANK_PAGE_SHARE=0.5`) AND total pages ≥ 2 → `ValueError`. (With `VISION_LLM_TYPE=none`, scanned PDFs with ≤ 50% text pages pass validation and ingest garbage.)

**Unicode normalization:** NFC normalization (`unicodedata.normalize("NFC", text)`) is applied on all PDF fallback paths. This matters for Arabic — different composers of the same Unicode character (e.g., hamza variants) must be canonically unified before embedding.

---

### Step 5 — Store Extracted Text

Extracted text is uploaded back to the PVC as a `.md` or `.txt` blob at a path like:
```
/mnt/filestore/<tenant_path>/texts/<uuid>.md
```
This path is recorded in the SQL `dbo.chatbot_files.extracted_text_path` column. It is used for audit and to detect when the extracted text changes on re-index (old text blob is deleted).

---

### Step 6 — Chunking

**AutoChunker** selects strategy by scanning the extracted text for ATX headings (`^#{1,6} .+`):

| Condition | Chunker used |
|---|---|
| ATX headings found in text | **HeadingChunker** — splits on `##`/`###` section boundaries |
| No ATX headings | **SlidingChunker** — fixed-size sliding window |

**Parameters (both chunkers):**
- `CHUNK_SIZE = 4000` characters
- `CHUNK_OVERLAP = 200` characters

**HeadingChunker behaviour (PDFs, DOCX, PPTX, XLSX, HTML):**
- Each chunk = one document section.
- If a section exceeds 4000 chars, it is sub-split with overlap.
- Page number extracted from `# Page N` heading markers embedded by the PDF extractor.
- Metadata on each chunk: `section_heading`, `page_number`, `arabic_refs` (article/clause references extracted by regex from Arabic text).

**SlidingChunker behaviour (plain text, EML, MSG, files without headings):**
- For PDF files routed here: splits on `PAGE_BREAK` delimiters first, then applies 4000-char window within each page.
- Each chunk carries `page_number` metadata.
- **Arabic concern:** 4000 characters is a character count, not a word or sentence count. Arabic words in regulatory text average longer in UTF-8 (3–4 bytes each due to Arabic script) but the splitter counts Python Unicode characters (1 per Arabic letter), so character count ≈ word count is similar to English. However, `RecursiveCharacterTextSplitter` splits on `\n\n`, `\n`, ` `, then individual characters — an Arabic paragraph with no spaces between RTL tokens can be split at an arbitrary character position mid-word.

**Post-chunking: Aggregate summary chunks** (`AGGREGATE_CHUNKS_ENABLED=True`, `AGGREGATE_CHUNKS_MIN_ITEMS=3`):
- After splitting, the chunker scans for sections that enumerate ≥ 3 distinct items (Arabic article references, numbered sub-headings).
- For each such section, one synthetic "inventory" chunk is appended. This chunk lists all items so a "how many X are there?" query can be answered from a single retrieved passage.
- These are appended to the regular chunks before embedding. They share the same `source_file_id`.

**Chunk metadata fields stored in MongoDB:**
```json
{
  "textContent": "...",
  "vectorContent": [4096 floats],
  "embeddingModel": "qwen3-embedding-8b-mig",
  "metadata": {
    "file_id": "...",
    "file_name": "policy.pdf",
    "source_file_id": "<uuid>",
    "page_number": 3,
    "section_heading": "المادة 5: متطلبات الحوكمة",
    "arabic_refs": ["المادة 5", "البند 5.1"],
    "document_key": "...",
    "language": "ar",
    "is_latest": true,
    "chunk_index": 12,
    "chunk_type": "content"   ← or "section_summary" / "aggregate"
  }
}
```

---

### Step 7 — Embedding

**Model:** `qwen3-embedding-8b-mig`
**Endpoint:** `https://llmapi.govai.ae` (resolved to `10.231.255.253`)
**Backend:** `EMBEDDING_TYPE=litellm` (LiteLLM-compatible OpenAI API)
**Dimension:** **4096**
**Batch size:** 32 chunks per HTTP request (`EMBEDDING_BATCH_SIZE=32`)
**Timeout per call:** 60 seconds (`EMBEDDING_TIMEOUT=60.0`)
**Retries:** 3 (`EMBEDDING_MAX_RETRIES=3`), exponential backoff: 1s, 2s, 4s
**Retry statuses:** `429, 500, 502, 503, 504`

Embedding runs synchronously, wrapped in `asyncio.to_thread` to avoid blocking the event loop.

**Startup dimension check:** At worker startup, one test embedding call is made. If the returned vector is not exactly 4096 dimensions, the service refuses to start. If the endpoint is unreachable, it logs a warning and continues (the check is only advisory at startup; real errors surface on first ingest).

**Arabic-specific concern:** `qwen3-embedding-8b-mig` is a multilingual model from Qwen. Its Arabic performance depends on its training corpus. If Arabic regulatory text produces vectors that cluster poorly (i.e., semantically similar Arabic passages are distant in the 4096-dim space), retrieval quality degrades. This cannot be detected without a labelled Arabic query set.

---

### Step 8 — Write to Vector Store

**Store:** MongoDB at `10.228.146.3:27018`, database `chatbot`

For Arabic documents, chunks are written to `chatbot_policies_ar`.

Each chunk is inserted as a MongoDB document. A unique `source_file_id` (UUID) is generated for this ingest run and attached to every chunk of this batch. This is the deletion key — when a file is deleted or re-indexed, all chunks sharing this ID are hard-deleted from MongoDB.

**On re-index:** The worker scans ALL 6 collections (3 active + 3 disabled) for chunks matching the previous `source_file_id`. This handles the edge case where a document was re-uploaded with a different `document_language` tag (e.g., re-labelled from `en` to `ar`).

**MongoDB vector index:**
- Index name: `vector_index`
- Type: Atlas Vector Search (`$vectorSearch`, HNSW) or brute-force cosine fallback if Atlas is unavailable
- `VECTOR_SEARCH_EXACT=false` → ANN (approximate) with overfetch multiplier `10×`

**MongoDB text index:**
- Index name: `text_search_index`
- Used by the `$text` MongoDB lexical search path (only if `LEXICAL_SEARCH=text`; the default is `LEXICAL_SEARCH=bm25` which is in-process)

---

### Step 9 — Post-Ingestion Side-Effects

After vector store write succeeds, three background HTTP calls are fired as fire-and-forget async tasks to the chatbot-service pod at `http://chatbot-service:8000` (`CHATBOT_SERVICE_URL`).

#### 9a — Catalog Refresh
```
POST http://chatbot-service:8000/internal/catalog/refresh
X-Internal-Token: <INTERNAL_API_SECRET>
```
Rebuilds the in-memory KB catalog: a list of all document names and descriptions. Used by rewrite and intent prompts to give the LLM context on what the KB contains. TTL: 60 seconds (`KB_CATALOG_CACHE_SECONDS=60.0`).

#### 9b — Arabic Terminology Extraction *(Arabic / mixed documents only)*
```
POST http://chatbot-service:8000/internal/terminology/extract/{file_id}?lang=ar&vsid={source_file_id}
X-Internal-Token: <INTERNAL_API_SECRET>
```
- The chatbot-service LLM (`glm-5.3`) reads the newly indexed chunks and extracts domain-specific Arabic terms.
- Terms are stored in MongoDB collection `chatbot_terminology_ar`, keyed by `file_id`.
- At query time, all terms across all documents are merged, deduplicated, and capped at **200 terms**, then injected into the answer prompt as a mandatory glossary.
- **In-process cache TTL: 60 seconds** — terms are reloaded from MongoDB at most once per minute.
- **If this call fails silently** (timeout, network error, MongoDB write error): the glossary for that document is missing. The chat pipeline falls back to generic LLM Arabic vocabulary — a known source of incorrect or inconsistent Arabic terminology in answers.

#### 9c — LLM Summary Chunk Generation
```
POST http://chatbot-service:8000/internal/summary/generate/{file_id}?lang=ar&vsid={source_file_id}
```
- For each document section with ≥ 2 chunks (`SUMMARY_SECTION_MIN_CHUNKS=2`), the LLM reads up to **24,000 chars** (`SUMMARY_SECTION_MAX_CHARS=24000`) of the section's concatenated chunks.
- Generates a dense summary chunk. This chunk is embedded with `qwen3-embedding-8b-mig` and written to `chatbot_policies_ar` with `chunk_type=section_summary`.
- Helps answer counting/overview questions about a document section.

#### 9d — Comparison Chunk Generation *(versioned documents)*
```
POST http://chatbot-service:8000/admin/documents/{document_key}/generate-comparison
```
Triggered for every upload. Silently skipped if fewer than 2 versions exist.

---

### Step 10 — SQL Record Update

On success:
- `dbo.chatbot_files.vector_store_file_id` = `source_file_id`
- `dbo.chatbot_files.extracted_text_path` = PVC path of the `.md` text blob
- Status → `COMPLETED`
- If the previous `extracted_text_path` differs, old text blob is deleted from PVC.

On permanent failure (dead-letter after 3 retries):
- Status → `FAILED`
- `dbo.chatbot_files.processing_error` = first 1000 chars of error message (`WORKER_ERROR_MESSAGE_MAX_CHARS=1000`)

**Ingest recovery watchdog:** Every 300 seconds (`INGEST_RECOVERY_INTERVAL_SECONDS=300`), a background task scans for files stuck in `PENDING` or `PROCESSING` for more than **1800 seconds** (`INGEST_RECOVERY_STUCK_SECONDS=1800`) and requeues them.

---

---

# Part 2: Chat Flow (Arabic Query)

### Step 1 — Request & Session Load

**Pod:** `chatbot-service`

1. `POST /chat/{session_id}/messages` (or `/chat/stream/{session_id}`).
2. Auth: `DISABLE_AUTH=True` — no JWT check. Tenant headers `X-Entity-Id`, `X-Tenant-Id`, `X-User-Id` are read from the request (injected by the platform proxy). Validated against `INTERNAL_API_SECRET`.
3. Session is loaded from SQL `dbo.chatbot_session`. Conversation history (prior turns) is read from `dbo.chatbot_history`.
4. Rate limit: **30 requests/user/minute** (`CHAT_RATE_LIMIT_PER_MINUTE=30`), counted in Redis. If Redis is unreachable, counted in memory per pod.

---

### Step 2 — Intent Classification

**Model:** `glm-5.3` (or `LLM_INTENT_MODEL` if set — currently unset)
**Triggered when:** message is ≤ **12 words** (`INTENT_MAX_WORDS=12`) AND `INTENT_ROUTING_ENABLED=True`

**Sub-steps:**

**A. Bare greeting fast-path (no LLM call):**
Single-word greetings (`hi`, `hello`, `مرحبا`, etc.) return immediately with a time-aware canned reply. No model call.

**B. LLM intent classification:**
Prompt contains:
- Last **4 turns** of conversation history (`INTENT_HISTORY_TURNS=4`), each capped at **400 chars** (`INTENT_HISTORY_CHARS=400`)
- Current query
- KB catalog (document names + descriptions), capped at **3500 chars** (`KB_CATALOG_RENDER_MAX_CHARS=3500`)
- `KB_OVERVIEW_ENABLED=false` — catalog is provided to the model but document names are blocked from appearing in replies

The model classifies as one of:
- `greeting` → return canned reply, no search
- `overview` → blocked (`KB_OVERVIEW_ENABLED=false`), replaced with: *"I couldn't find relevant information..."*
- `search` → continue to full pipeline

**Language guard:** After the reply is generated, the system checks if it is in the same script as the query (`LANGUAGE_SCRIPT_SHARE=0.6` — a script must hold ≥ 60% of letters to "count"). If Arabic query returns English reply → prompt is retried once with appended instruction `"IMPORTANT: write the entire answer in Arabic."` If still wrong after 2 attempts → full pipeline runs anyway.

**Short-circuit:** If intent is `greeting` or `overview`, the full pipeline (embedding, search, rerank, answer) is skipped entirely.

---

### Step 3 — Query Rewrite & Expansion

**Model:** `glm-5.3` (or `LLM_REWRITE_MODEL` / `LLM_HELPER_MODEL` if set — currently unset)
**Always runs** (not short-circuited by intent=search)

**Prompt inputs:**
- Last **6 turns** of conversation history (`REWRITE_HISTORY_TURNS=6`), each capped at **600 chars** (`REWRITE_HISTORY_CHARS=600`)
- Last Q&A pair kept at up to **2000 chars** (`REWRITE_LAST_TURN_CHARS=2000`) for resolving follow-ups ("point 3", "the previous requirement")
- KB catalog
- Expansion budget: target **6 queries** (`REWRITE_EXPANSION_BUDGET=6`), hard ceiling **8** (`REWRITE_MAX_QUERIES=8`)

**Model output (JSON):**
```json
{
  "questions": ["<rephrased query 1>", "<rephrased query 2>", ...],
  "language": "arabic",
  "standalone": "<self-contained rephrasing for context-free use>"
}
```

**List query expansion** (`LIST_EXPANSION_ENABLED=True`, `LIST_EXPANSION_MAX_EXTRAS=9`):
If the query is detected as a "list" query (asking for stages, phases, steps, requirements), ordinal sub-queries are injected:
- For Arabic: `"الأول ..."`, `"الثاني ..."`, `"الثالث ..."` etc., up to 9 extras
- Purpose: each numbered section of the expected answer has a matching search vector

**Arabic-specific concern:** The rewrite model must produce Arabic search queries for Arabic input. If `glm-5.3` rewrites an Arabic question into English, the vector search will run English-encoded queries against Arabic-encoded chunks in `chatbot_policies_ar` — the qwen3 multilingual embedding bridges this to some degree (`CROSS_LINGUAL_SEARCH_ENABLED=True`), but it is not ideal.

---

### Step 4 — Vector Search (Hybrid, per rewrite query)

**Collection selection for Arabic:**
- Primary: `chatbot_policies_ar`
- Cross-lingual: `chatbot_policies` (English collection) is ALSO searched (`CROSS_LINGUAL_SEARCH_ENABLED=True`)
- Fallback: if the Arabic collection returns fewer than **5 hits** (`ARABIC_SEARCH_MIN_HITS=5`), the mixed collection is also searched
- Arabic queries fetch `ceil(35 × 1.5) = 53` candidates per sub-query (`SEARCH_RESULT_LIMIT=35`, `ARABIC_SEARCH_LIMIT_MULTIPLIER=1.5`) vs 35 for English

**For each rewrite query, the pipeline runs:**

#### 4a — Embedding the query

The rewrite query is passed to `qwen3-embedding-8b-mig` → returns a **4096-dim** vector.
Same model, same endpoint as ingestion. Same batch call but for one text.

#### 4b — Semantic (Vector) Search

MongoDB `$vectorSearch` pipeline on `chatbot_policies_ar`:
- Index: `vector_index` (HNSW, ANN)
- Candidates pre-fetched: `53 × 10 = 530` (overfetch multiplier `VECTOR_OVERFETCH_MULTIPLIER=10`)
- Returned: 53 hits
- Filter: `metadata.is_active = true` (excludes disabled/deactivated files)
- Optional version filter: when user asked for a specific version, `metadata.is_latest` or `metadata.version` is added to the filter

#### 4c — Lexical (BM25) Search

**`LEXICAL_SEARCH=bm25`** — in-process BM25 (not MongoDB `$text`):
- An in-memory BM25 index is built from all chunk texts in the collection at search time
- BM25 parameters for Arabic collection: `k1=1.5` (`BM25_K1`), `b=0.4` (`BM25_B_AR` — lower than the standard `0.75` to avoid penalising long Arabic regulatory chunks)
- For English collection: `b=0.75` (`BM25_B`)
- BM25 text includes: `textContent` + `section_heading` (prepended if not in text) + `arabic_refs` (space-joined article references)
- Returns 53 hits ranked by BM25 score

**Arabic BM25 concern:** BM25 is applied to raw Arabic text. Arabic is morphologically rich — the same root produces many forms (كتب, كاتب, مكتوب, يكتب). There is no Arabic stemmer in this BM25 implementation. A query for "الحوكمة" will only match chunks where that exact surface form appears, not morphological variants. This limits BM25 recall for Arabic significantly compared to English.

#### 4d — Reciprocal Rank Fusion (RRF)

Merge semantic and lexical hit lists by rank (scores are incompatible between cosine similarity and BM25):

```
score(doc) = Σ [ weight / (k + rank + 1) ] over each list the doc appears in
```

- Vector list weight: `1.0`
- Lexical list weight: `0.5` (`HYBRID_LEXICAL_WEIGHT=0.5`)
- `k = 10` (`HYBRID_RRF_K=10`) — small value, so top of each list dominates
- Each list pre-fetched to depth = `max(53 × 4, 60) = 212` (`HYBRID_FUSION_DEPTH_MULTIPLIER=4`, `HYBRID_FUSION_DEPTH_MIN=60`)
- Fused, re-ranked list trimmed to **53 hits** (the Arabic-boosted limit)

#### 4e — Multi-query fusion

Each of the N rewrite queries produces its own fused result list. All lists are merged again by RRF with `QUERY_FUSION_RRF_K=10`.

#### 4f — Neighbour chunk expansion

For each top hit, up to **5 successor chunks** (by `chunk_index`, same document, same `source_file_id`) are fetched and appended (`NEIGHBOUR_CHUNKS=5`, plus 1 predecessor). This pulls in content that immediately follows a retrieved chunk but ranked too low on its own — the main failure mode when a topic spans multiple pages. Chunks without a `chunk_index` field (older indexed documents) are silently skipped.

**After expansion:**
- De-duplicate by chunk UUID.
- Apply `MIN_RELEVANCE_SCORE=0.0` filter (currently disabled — keeps all hits).
- Feed to reranker.

---

### Step 5 — Rerank

**Model:** `glm-5.3` (or `LLM_RERANK_MODEL` / `LLM_HELPER_MODEL` — currently unset → main model)

**Inputs:**
- Up to **120 candidate passages** (`RERANK_MAX_CANDIDATES=120`), best fused score first
- Each passage truncated to **2500 chars** (`RERANK_PASSAGE_CHARS=2500`)
- Up to **2 `section_summary` chunks** are pinned into the candidates regardless of score (`RERANK_SUMMARY_PINS=2`)

**Prompt:** Shows the query (and standalone rephrasing) + all candidates numbered. Asks the model to re-order them by relevance to the query. Model returns the ordered list of chunk IDs.

**Output:** Top **18 passages** (`RERANK_TOP_K=18`) kept for the answer.

**`RERANK_SHORT_IDS=false`** — model writes full 36-char UUIDs back (not the 8-char shortcut).

**Arabic concern:** The rerank model (`glm-5.3`) must correctly judge relevance between an Arabic query and Arabic passage text. If the model's Arabic comprehension is weaker than English, it may reorder passages incorrectly — prioritising lexically-matching but semantically-weak chunks over better-matching ones.

---

### Step 6 — Context Assembly

1. The 18 reranked passages are formatted as numbered context blocks:
   ```
   [1] Document: policy.pdf | Page: 3
   <text of chunk>
   [2] Document: policy.pdf | Page: 4
   ...
   ```
2. The Arabic glossary is loaded from MongoDB `chatbot_terminology_ar`:
   - All documents' term lists are merged, deduplicated, capped at **200 terms**
   - In-process cached for **60 seconds** (`_TERMS_CACHE_TTL=60.0`)
   - If MongoDB is unreachable or empty → empty glossary (fallback to general Arabic instruction)
3. Version scope: if the user asked for a specific version, passages are labelled accordingly.

---

### Step 7 — Answer Generation

**Model:** `glm-5.3`
**Temperature:** `0.1`
**Timeout:** 600 seconds (`LLM_HTTP_TIMEOUT_SECONDS=600.0`)
**Fallback:** `glm-5` (if `glm-5.3` errors before first token)

The answer prompt contains:

1. **Context block** — 18 numbered passages
2. **User profile block** (if `USER_CONTEXT_RECENT_QUESTIONS > 0` — currently 0, disabled)
3. **13 hard rules** (apply to all languages):
   - Answer only from retrieved context
   - Never infer/guess/extrapolate
   - Never generate code, emails, documents
   - Never give opinions or speculative statements
   - Reproduce tables and formulas character-for-character — never reorder
   - Never merge counts across different source documents
   - Never copy large sections verbatim
   - Cite with inline `[n]` markers — no bibliography section
4. **Arabic-specific instructions** (injected when `language == "arabic"`):
   - Write entire answer in Arabic
   - Reproduce ALL Arabic words from passages **exactly** — no substitution, no paraphrasing
   - Preserve all-caps acronyms exactly (DESC, NCA, SAMA, CBUAE, ADSIC, UAE, etc.) — never expand
   - Never add Arabic qualifiers, adjectives, or entity names not present in the retrieved text
   - Never infer content of a مادة/بند/فقرة from training knowledge
   - Copy numeric expressions (min/max/range) exactly, including words like الأدنى/الأقصى
   - **Mandatory glossary block:** if glossary is non-empty:
     ```
     MANDATORY TERMINOLOGY — the following Arabic terms were extracted directly
     from the policy documents. Use these exact terms:
     - الحيوية
     - الاعتماد المتبادل
     ...
     ```
5. **Language line** — explicit: `"The query is in Arabic, so write the whole answer in Arabic."`
6. **Off-topic refusal:** `"I am sorry I can not respond. Please ask questions related to the topics in my knowledge base"` translated into Arabic.

**Wrong-script retry:** After answer is received, `script_of(answer)` checks if Arabic script dominates (≥ 60% of letter characters). If the answer came back in English → prompt is retried once with appended: `"IMPORTANT: write the entire answer in Arabic."` If still wrong after 2 attempts → answer returned as-is, warning logged.

---

### Step 8 — Translation Step (English → Arabic)

**When this runs:** When `language="arabic"` (detected in rewrite step) BUT the answer was generated from English-language chunks (retrieved from `chatbot_policies`, the English collection, via cross-lingual search). The script check in Step 7 catches if the LLM answered in English despite instructions.

**More precisely**, this is a separate LLM call that runs when the answer is in English and the query is in Arabic — detected by `answered_in_query_script(query, answer)` returning False.

**Model:** `glm-5.3` (or `LLM_TRANSLATE_MODEL` / `LLM_HELPER_MODEL` — currently unset → main model)

**Prompt inputs:**
- Original Arabic query (fenced as `<user_query>`)
- English answer text (fenced as `<answer>`)
- Mandatory instruction: preserve `[n]` citation markers exactly in position
- Mandatory instruction: preserve all-caps acronyms exactly — never expand
- Arabic glossary block (if available) — same 200-term list from `chatbot_terminology_ar`
- If no glossary: general instruction to use فصحى (formal Arabic) with regulatory terminology

**Expected output (strict JSON):**
```json
{
  "final_answer": "<full Arabic translation of the answer>"
}
```

**Validation:**
- If JSON cannot be parsed → main model is used as fallback with appended `TRANSLATE_RETRY_REMINDER`
- If translated answer is shorter than 50% of the original (`TRANSLATION_MIN_RATIO=0.5`) → assumed the model summarised instead of translating; fallback applies

**Known failure modes:**
1. `glm-5.3` expands `SAMA` to `هيئة النقد العربي السعودي` despite the explicit instruction. This substitutes one organisation name for another.
2. The model re-sentences the answer (combining two sentences into one) and citation markers shift positions or are lost.
3. The model interprets the glossary block as an instruction to inject framework terms not in the original answer.

---

### Step 9 — Citation Resolution & Final Response

1. `[n]` markers in the final Arabic answer are resolved to clickable citation links:
   - Format: `[Document Name, Pg: N]` with inline CSS `color:#eed202`
   - Document name truncated to **18 chars** (`CITATION_LABEL_NAME_WIDTH=18`)
   - Link target: `{CHATBOT_BASE_URL}/files/download-by-name?...` → `http://chatbot-api.apps.dda-desc-az1-01.desccii.local/files/...`
2. Final answer + citations written to `dbo.chatbot_history`.
3. Turn trace written to `dbo.chatbot_trace` (kept 180 days, `TRACE_RETENTION_DAYS=180`): includes all rewrite queries, all retrieved passages with scores, reranked order, model used, timing.
4. Audit record written to `dbo.chatbot_audit`: actor, action=`chat`, timing ms.

---

## End-to-End Timing Budget (approximate)

| Step | Model call? | Typical cost |
|---|---|---|
| Bare greeting | No | < 10 ms |
| Intent check | `glm-5.3` (1 call) | ~300–800 ms |
| Query rewrite | `glm-5.3` (1 call) | ~500 ms–1.5 s |
| Embedding query | `qwen3-embedding-8b-mig` | ~100–300 ms |
| Vector + BM25 search | MongoDB + in-process | ~200–600 ms |
| Neighbour expansion | MongoDB | ~100 ms |
| Rerank | `glm-5.3` (1 call, 120 passages) | ~1–3 s |
| Answer generation | `glm-5.3` (1 call, 18 passages) | ~2–8 s (streaming) |
| Translation (if needed) | `glm-5.3` (1 call) | ~1–3 s |
| **Total (non-streaming, Arabic, no intent short-circuit)** | | **~5–17 s** |

---

## Arabic-Specific Risk Matrix

| # | Stage | Parameter / Component | Risk |
|---|---|---|---|
| 1 | Ingestion Step 1 | `document_language` manually set | Wrong collection assignment; no auto-detection |
| 2 | Ingestion Step 4 | PDF extraction (`pdfminer`) | Arabic PDFs with visual-order glyph encoding produce garbled text that passes validation |
| 3 | Ingestion Step 4 | `VISION_LLM_TYPE=none` | Scanned-only Arabic PDFs (no text layer) produce empty or near-empty extraction; images fail completely |
| 4 | Ingestion Step 6 | `CHUNK_SIZE=4000`, SlidingChunker | Character-boundary splits may cut mid-word on Arabic text with no whitespace |
| 5 | Ingestion Step 7 | `qwen3-embedding-8b-mig` (4096-dim) | Arabic vector space quality unknown without labelled query evaluation |
| 6 | Ingestion Step 9b | Terminology extraction HTTP call | Best-effort fire-and-forget; silent failure leaves `chatbot_terminology_ar` incomplete |
| 7 | Chat Step 3 | `glm-5.3` rewrite | Rewrite may produce English search queries for Arabic input; cross-lingual search partially compensates |
| 8 | Chat Step 4c | In-process BM25, no Arabic stemmer | BM25 keyword recall is poor for Arabic morphological variants |
| 9 | Chat Step 5 | Rerank with `glm-5.3` | Arabic relevance judgement quality depends on model's Arabic comprehension |
| 10 | Chat Step 7 | Arabic prompt instructions | `glm-5.3` may add Arabic qualifiers or expand organisation names despite explicit prohibition |
| 11 | Chat Step 8 | Translation step | Acronym expansion (SAMA → full name), citation marker drift, glossary injection of unlisted terms |
| 12 | Chat Step 7/8 | Glossary TTL 60 s | Newly indexed Arabic document's terms may be invisible for up to 60 s after ingestion |
| 13 | Infrastructure | `hostAliases` IP `10.231.255.253` | LiteLLM proxy IP is hardcoded in both deployment YAMLs; a cluster failover to a different IP requires manual YAML update and pod restart |
