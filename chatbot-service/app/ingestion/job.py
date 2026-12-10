"""Orchestrate the full ingestion pipeline for one file.

Steps:
  1. Download raw bytes from storage.
  2. Route to the right extractor by file extension.
  3. Validate extracted text (non-empty, blank-page check).
  4. Upload extracted text back to storage (for audit trail and retry resilience).
  5. Chunk the text with AutoChunker.
  6. Embed chunks (synchronous, run in thread).
  7. Write embedded records to the vector store.

Returns (extracted_text_path, source_file_id):
  - extracted_text_path is written to the SQL file row so it can be audited.
  - source_file_id ties the vector-store chunks to the SQL row; deleting the
    file later deactivates exactly this batch.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from app.config import Settings
from app.ingestion.chunking.auto import make_chunker
from app.ingestion.indexing.aggregator import generate_aggregate_chunks
from app.ingestion.extraction.router import (
    MARKDOWN_SUFFIXES,
    VISION_SUFFIXES,
    blank_page_share,
    has_text,
    route,
)
from app.ingestion.indexing.embedder import embed_chunks
from app.ingestion.indexing.writer import write_to_vector_store
from app.services.embedding.embedding_service import EmbeddingService
from app.services.storage.storage_service import FileStorageService
from app.services.vector.vector_store import VectorStore

if TYPE_CHECKING:
    from app.ingestion.vision.service import VisionService

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Path helpers (inlined; no cross-service HTTP calls needed in the merged service)
# ---------------------------------------------------------------------------

def _file_extension(path: str) -> str:
    """Lowercased extension including the dot ('' if none)."""
    return os.path.splitext(os.path.basename(path))[1].lower()


def _text_blob_path(source_path: str, unique: str, extension: str = ".txt") -> str:
    """Store-relative path for the extracted text derived from `source_path`."""
    name = f"texts/{unique}{extension}"
    directory = os.path.dirname(source_path)
    return f"{directory}/{name}" if directory else name


def _store_relative(reference: str) -> str:
    """Reduce a stored file reference to a store-relative path.

    File records may hold a full Azure https URL or a relative path depending on
    the backend. The local storage backend returns a relative path; Azure returns
    a URL. Both reach the same file once stripped down.
    """
    if not reference:
        return ""
    parsed = urlparse(reference)
    if parsed.scheme not in ("http", "https"):
        return reference.lstrip("/")
    path = parsed.path.strip("/")
    return path.split("/", 1)[1] if "/" in path else path


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def ingest_file(
    file_path: str,
    collection_name: str,
    document_metadata: dict,
    storage_service: FileStorageService,
    vector_store: VectorStore,
    embedding_service: EmbeddingService,
    vision_service: VisionService,
    settings: Settings,
    is_policy: bool = True,
) -> tuple[str, str]:
    """Extract, chunk, embed, and index one file.

    Args:
        file_path:          Store-relative (or Azure URL) path to the uploaded file.
        collection_name:    MongoDB collection to index into.
        document_metadata:  Document-level metadata stamped onto every chunk
                            (file_name, language, source_file_id, …).
        storage_service:    Reads the uploaded file and stores the extracted text.
        vector_store:       Receives the embedded chunk records.
        embedding_service:  Generates embedding vectors for each chunk.
        vision_service:     Used only by the image extractor; may have llm=None
                            when VISION_LLM_TYPE='none'.
        settings:           CHUNK_SIZE, CHUNK_OVERLAP, MAX_BLANK_PAGE_SHARE.
        is_policy:          True → SlidingChunker numbers chunks by page when
                            heading-based chunking is not applicable.

    Returns:
        (extracted_text_path, source_file_id)
    """
    store_path = _store_relative(file_path)
    suffix = _file_extension(store_path)

    # 1. Download.
    if not await storage_service.exists(store_path):
        raise FileNotFoundError(f"'{store_path}' does not exist in the file store.")
    raw = (await storage_service.download_file(store_path)).read()

    # 2. Extract.
    extract = route(suffix)
    text = await extract(raw, vision_service, suffix)

    # 3. Validate.
    if not has_text(text):
        raise ValueError(
            f"No text could be extracted from '{store_path}' (extension '{suffix}'). "
            "The file may be empty, an image/scan without readable text, or the "
            "extraction step returned no content."
        )
    blank, pages = blank_page_share(text)
    if pages >= 2 and blank / pages > settings.MAX_BLANK_PAGE_SHARE:
        raise ValueError(
            f"Only {pages - blank} of {pages} pages of '{store_path}' had readable text. "
            "Check the file, or set VISION_LLM_TYPE so scanned pages are transcribed."
        )

    # 4. Upload extracted text.
    text_extension = (
        ".md" if suffix in MARKDOWN_SUFFIXES or suffix in VISION_SUFFIXES else ".txt"
    )
    extracted_text_path = _text_blob_path(store_path, str(uuid.uuid4()), text_extension)
    await storage_service.upload_text(extracted_text_path, text)
    logger.info("Extracted text stored at %s", extracted_text_path)

    # 5. Chunk.
    chunker = make_chunker(settings, by_page=is_policy)
    chunks = chunker.split(text)
    if not chunks:
        logger.warning("Chunking produced no chunks from %s — nothing to index.", store_path)
        return extracted_text_path, str(uuid.uuid4())

    # 5b. Aggregate summary chunks: inventory chunks for multi-page lists.
    #     Appended before embedding so they share the same source_file_id and
    #     are deleted automatically when the document is removed.
    if settings.AGGREGATE_CHUNKS_ENABLED and chunks:
        agg = generate_aggregate_chunks(
            chunks,
            file_name=os.path.basename(store_path),
            min_items=settings.AGGREGATE_CHUNKS_MIN_ITEMS,
        )
        if agg:
            logger.info(
                "Generated %d aggregate summary chunk(s) for %s.", len(agg), store_path,
            )
            chunks = chunks + agg

    # 6. Embed (sync, run in thread).
    records = await asyncio.to_thread(embed_chunks, chunks, embedding_service)

    # 7. Write to vector store.
    source_file_id = await write_to_vector_store(
        records=records,
        collection_name=collection_name,
        document_metadata=document_metadata,
        file_path=store_path,
        vector_store=vector_store,
    )

    logger.info(
        "Ingested %s → %d chunks → collection '%s' (source_file_id=%s).",
        store_path, len(records), collection_name, source_file_id,
    )
    return extracted_text_path, source_file_id
