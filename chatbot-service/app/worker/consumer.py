"""Knowledge-base queue worker: ingest a file entirely in-process.

In the merged service there is no separate parsing/indexing RPC — `ingest_file`
(app/ingestion/job.py) does extraction, chunking, embedding and vector-store
write in one step, in this same process.

Three public functions:
  add_file_handler  — full end-to-end ingest for one CREATE task.
  process_message   — routes a queue message to add_file_handler.
  handle_dead_letter — marks a permanently failed file row as FAILED.

Both process_message and handle_dead_letter match the signature the queue
service's run_worker expects (payload, operation_id, **kwargs).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

# Keeps fire-and-forget tasks alive until they complete (prevents GC mid-execution).
_background_tasks: set[asyncio.Task] = set()


def _bg(task: asyncio.Task) -> asyncio.Task:
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task

from fastapi import HTTPException, status

from app.config import Settings, collection_name_for, disabled_collection_name_for
from app.controllers.file_controller import FileController
from app.controllers.version_controller import sync_document
from app.ingestion.job import ingest_file
from app.logic.audit import record_audit

if TYPE_CHECKING:
    from app.ingestion.vision.service import VisionService
from app.logic.files import extract_blob_path_from_url
from app.logic.kb_jobs import (
    collection_for,
    failure_reason,
    file_fields,
    file_id_of,
    file_record_params,
    index_metadata,
    is_create,
    should_ingest,
    source_path,
    stale_chunk_sets,
)
from app.models.files import FileInDB, ProcessingStatus
from app.services.db.database_service import DatabaseService
from app.services.db.stored_procedures import StoredProcedures
from app.services.embedding.embedding_service import EmbeddingService
from app.services.storage.storage_service import FileStorageService
from app.services.vector.vector_store import VectorStore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

async def _mark(fc: FileController, file_id, ps: ProcessingStatus) -> None:
    try:
        await fc.update_processing_status(file_id, ps)
    except Exception:
        logger.warning("Could not mark file %s as '%s'.", file_id, ps.value, exc_info=True)


async def _current_row(fc: FileController, file_id) -> FileInDB | None:
    try:
        return await fc.get_file_by_id(file_id)
    except HTTPException as e:
        if e.status_code == status.HTTP_404_NOT_FOUND:
            return None
        raise


def _wanted(row: FileInDB | None) -> bool:
    return should_ingest(row is not None, row is not None and row.is_active)


async def _discard_chunks(
    vector_store: VectorStore,
    ids: list[str],
    collection_name: str,
    settings: Settings | None = None,
) -> None:
    # Scan all 6 collections when settings is provided so stale chunks are found
    # even if the file's language changed between ingest runs (e.g. en → ar reindex).
    # Falls back to the single target_collection when settings is unavailable.
    if settings is not None:
        all_cols = [
            col
            for _l in ("en", "ar", "mixed")
            for col in (collection_name_for(_l, settings), disabled_collection_name_for(_l, settings))
        ]
    else:
        all_cols = [collection_name]
    for vsid in ids:
        deleted = 0
        for col in all_cols:
            try:
                deleted += await vector_store.hard_delete_by_source_id(
                    source_file_id=vsid, collection_name=col,
                )
            except Exception:
                logger.warning("Could not remove KB document %s from '%s'; chunks may be orphaned.", vsid, col, exc_info=True)
        if deleted:
            logger.info("Removed superseded KB document %s (%d chunk(s) across all collections).", vsid, deleted)
        else:
            logger.debug("No stale chunks found for superseded KB document %s.", vsid)


# ---------------------------------------------------------------------------
# Main task handler
# ---------------------------------------------------------------------------

async def add_file_handler(
    payload: dict,
    settings: Settings,
    db_service: DatabaseService,
    storage: FileStorageService,
    embedding: EmbeddingService,
    vision: VisionService,
    vector_store: VectorStore,
    catalog=None,
) -> None:
    """Parse, chunk, embed, and index one file, then record the results in SQL.

    Safe to run more than once (retries, duplicate delivery). Each attempt
    indexes a fresh document and only the recorded one stays reachable; stale
    chunk sets are cleaned up on completion or failure.
    """
    file_id = None
    file_controller = FileController(db_service)
    t_start = time.perf_counter()
    ingest_ms: int | None = None
    user_id: str | None = None
    file_name: str | None = None

    try:
        file_id = file_id_of(payload)
        target_collection = collection_for(payload, settings)
        original_file_path = source_path(payload)

        row = await _current_row(file_controller, file_id)
        if not _wanted(row):
            logger.info("File %s no longer exists or was deleted; skipping.", file_id)
            return
        previous_vsid = row.vector_store_file_id
        old_text_path = row.extracted_text_path
        await _mark(file_controller, file_id, ProcessingStatus.PROCESSING)

        file_name, mimetype, user_id = file_fields(payload)

        blob_path = extract_blob_path_from_url(original_file_path)

        t_ingest = time.perf_counter()
        extracted_text_path, indexed_id = await ingest_file(
            file_path=blob_path,
            collection_name=target_collection,
            document_metadata=index_metadata(file_id, file_name, payload),
            storage_service=storage,
            vector_store=vector_store,
            embedding_service=embedding,
            vision_service=vision,
            settings=settings,
            is_policy=True,
        )
        ingest_ms = round((time.perf_counter() - t_ingest) * 1000)
        logger.info("File %s ingested; vector_id=%s (%dms)", file_id, indexed_id, ingest_ms)

        # Write results back to SQL.
        recorded = False
        seen_ids = [previous_vsid]
        try:
            row = await _current_row(file_controller, file_id)
            if _wanted(row):
                seen_ids.append(row.vector_store_file_id)
                await db_service.call_procedure(
                    StoredProcedures.UPSERT_FILE,
                    file_record_params(
                        file_id, file_name, mimetype, original_file_path,
                        extracted_text_path, indexed_id, user_id,
                    ),
                )
                recorded = True
                await _mark(file_controller, file_id, ProcessingStatus.COMPLETED)
                if old_text_path and old_text_path != extracted_text_path:
                    try:
                        await storage.delete_file(old_text_path)
                        logger.info("Deleted old text blob for file %s: %s", file_id, old_text_path)
                    except Exception:
                        logger.warning("Could not delete old text blob %s.", old_text_path, exc_info=True)
            else:
                logger.info("File %s deleted during ingestion; discarding chunks.", file_id)
        finally:
            stale = stale_chunk_sets(seen_ids, indexed_id, recorded)
            if stale:
                await asyncio.shield(_discard_chunks(vector_store, stale, target_collection, settings=settings))

        if not recorded:
            return

        # Elect the latest version on all version-sibling chunks.
        await sync_document(db_service, settings, payload.get("document_key"), collection_name=target_collection)

        # Notify the catalog service to refresh its descriptions.
        # When running as a worker process, the in-process catalog is unavailable
        # (catalog=None), so we fall back to the HTTP endpoint.
        if catalog is not None:
            await catalog.refresh()
        else:
            _bg(asyncio.create_task(_trigger_catalog_refresh(settings)))

        # For Arabic/mixed documents: rebuild the Arabic terminology glossary.
        lang = (payload.get("document_language") or "en").lower()
        if lang in ("ar", "mixed"):
            _bg(asyncio.create_task(_trigger_terminology_extract(settings, file_id, lang=lang, vector_store_file_id=indexed_id)))

        # Generate a dense inventory summary chunk for every document.
        if settings.SUMMARY_CHUNK_ENABLED:
            _bg(asyncio.create_task(_trigger_summary_generate(settings, file_id, lang=lang, vector_store_file_id=indexed_id)))

        # Auto-generate a prebaked comparison chunk whenever a new version is uploaded.
        # The comparison controller silently skips documents with only one version,
        # so firing this unconditionally is safe.
        if settings.COMPARISON_ENABLED:
            doc_key = payload.get("document_key")
            if doc_key:
                _bg(asyncio.create_task(_trigger_comparison_generate(settings, doc_key)))

        await record_audit(
            db_service, actor=user_id or "system", action="ingest",
            target=f"{file_id}:{file_name}", result="ok",
            detail={"ingest_ms": ingest_ms, "total_ms": round((time.perf_counter() - t_start) * 1000)},
        )

    except Exception as e:
        logger.exception("add_file_handler failed for file_id %s: %s", file_id, e)
        await record_audit(
            db_service, actor=user_id or "system", action="ingest",
            target=f"{file_id}:{file_name}", result="error",
            detail={"ingest_ms": ingest_ms, "total_ms": round((time.perf_counter() - t_start) * 1000), "error": str(e)},
        )
        raise


async def _trigger_catalog_refresh(settings: Settings) -> None:
    """Best-effort: ask the chatbot-service HTTP API to rebuild the KB catalog after indexing."""
    main_url = (settings.CHATBOT_SERVICE_URL or "").rstrip("/")
    if not main_url:
        return
    try:
        import httpx
        secret = getattr(settings, "INTERNAL_API_SECRET", None)
        headers = {"x-internal-token": secret.get_secret_value()} if secret else {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(f"{main_url}/internal/catalog/refresh", headers=headers)
    except Exception:
        logger.warning("Could not trigger catalog refresh after ingestion.", exc_info=True)


async def _trigger_summary_generate(
    settings: Settings,
    file_id,
    lang: str,
    vector_store_file_id: str | None,
) -> None:
    """Best-effort: ask the chatbot-service HTTP API to generate a document summary chunk."""
    main_url = (settings.CHATBOT_SERVICE_URL or "").rstrip("/")
    if not main_url:
        return
    try:
        import httpx
        url = f"{main_url}/internal/summary/generate/{file_id}?lang={lang}"
        if vector_store_file_id:
            url += f"&vsid={vector_store_file_id}"
        secret = getattr(settings, "INTERNAL_API_SECRET", None)
        headers = {"x-internal-token": secret.get_secret_value()} if secret else {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(url, headers=headers)
    except Exception:
        logger.warning("Could not trigger summary generation for file %s.", file_id, exc_info=True)


async def _trigger_terminology_extract(
    settings: Settings,
    file_id,
    lang: str,
    vector_store_file_id: str | None,
) -> None:
    """Best-effort: ask the chatbot-service HTTP API to rebuild the Arabic glossary for this file."""
    main_url = (settings.CHATBOT_SERVICE_URL or "").rstrip("/")
    if not main_url:
        return
    try:
        import httpx
        url = f"{main_url}/internal/terminology/extract/{file_id}?lang={lang}"
        if vector_store_file_id:
            url += f"&vsid={vector_store_file_id}"
        secret = getattr(settings, "INTERNAL_API_SECRET", None)
        headers = {"x-internal-token": secret.get_secret_value()} if secret else {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(url, headers=headers)
    except Exception:
        logger.warning("Could not trigger terminology extraction for file %s.", file_id, exc_info=True)


async def _trigger_comparison_generate(settings: Settings, document_key: str) -> None:
    """Best-effort: generate a prebaked comparison chunk after a new version is indexed.

    The comparison controller raises ValueError when fewer than 2 versions exist,
    so firing this for every upload (not just re-uploads) is safe — it's a no-op
    for first-time uploads.  Uses force=False so an existing comparison is not
    regenerated unless the caller explicitly requests it via the admin API.
    """
    main_url = (settings.CHATBOT_SERVICE_URL or "").rstrip("/")
    if not main_url:
        return
    try:
        import httpx
        url = f"{main_url}/admin/documents/{document_key}/generate-comparison"
        secret = getattr(settings, "INTERNAL_API_SECRET", None)
        headers = {"x-internal-token": secret.get_secret_value()} if secret else {}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers)
            if resp.status_code == 200:
                logger.info("Comparison chunk generated for '%s'.", document_key)
            else:
                logger.warning("Comparison generation for '%s' returned HTTP %d.", document_key, resp.status_code)
    except Exception:
        logger.warning("Could not trigger comparison generation for document '%s'.", document_key, exc_info=True)


# ---------------------------------------------------------------------------
# Queue callbacks (called by queue_service.run_worker)
# ---------------------------------------------------------------------------

async def process_message(
    payload: dict,
    operation_id: str,
    *,
    settings: Settings,
    db_service: DatabaseService,
    storage: FileStorageService,
    embedding: EmbeddingService,
    vision: VisionService,
    vector_store: VectorStore,
    catalog=None,
) -> None:
    """Route one queue message to add_file_handler."""
    action = payload.get("action_type")
    logger.info("[Worker] Task %s: action=%s", operation_id, action)
    if not is_create(payload):
        raise ValueError(f"Unsupported action_type '{action}' in payload.")
    await add_file_handler(
        payload=payload, settings=settings, db_service=db_service,
        storage=storage, embedding=embedding, vision=vision,
        vector_store=vector_store, catalog=catalog,
    )
    logger.info("[Worker] Task %s: completed.", operation_id)


async def handle_dead_letter(
    payload: dict,
    operation_id: str,
    error_message: str,
    *,
    db_service: DatabaseService,
    settings: Settings,
) -> None:
    """Mark a permanently failed file as FAILED in the database."""
    file_id = payload.get("file_id")
    if is_create(payload) and file_id is not None:
        try:
            await FileController(db_service).update_processing_status(
                file_id,
                ProcessingStatus.FAILED,
                failure_reason(error_message, settings.WORKER_ERROR_MESSAGE_MAX_CHARS),
            )
            logger.error("File %s permanently failed (task %s): %s", file_id, operation_id, error_message)
        except Exception:
            logger.exception("Could not record failure for file %s (task %s).", file_id, operation_id)
    else:
        logger.error(
            "Task %s (action=%s) permanently failed: %s",
            operation_id, payload.get("action_type"), error_message,
        )
