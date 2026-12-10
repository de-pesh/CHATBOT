"""Administrator-only views: audit trail, chat metrics, turn traces, retention, and maintenance."""
import contextlib
import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import Settings, collection_name_for, disabled_collection_name_for, get_settings
from app.controllers.hash_backfill import backfill_content_hashes
from app.controllers.version_controller import sync_all
from app.dependencies import (
    CurrentUserDep,
    get_db_service,
    get_file_storage_service,
    require_admin,
    require_real_accounts,
)
from app.logic.audit import (
    ACTION_AUDIT_PURGE,
    ACTION_HASH_BACKFILL,
    ACTION_VERSIONS_SYNC,
    audit_list_params,
    record_audit,
)
from app.logic.chat_records import page_of
from app.logic.metrics import metrics_report
from app.services.db.database_service import DatabaseService
from app.services.db.stored_procedures import StoredProcedures
from app.services.storage.storage_service import FileStorageService

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_real_accounts), Depends(require_admin)])

DbDep = Annotated[DatabaseService, Depends(get_db_service)]


@router.get(
    "/audit",
    summary="Admin audit trail",
    description="Who uploaded, deleted or was refused what, newest first.",
)
async def get_audit_log(
    db_service: DbDep,
    action: str | None = Query(None, max_length=50),
    actor: str | None = Query(None, max_length=255),
    page_number: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
) -> dict:
    rows, total = page_of(await db_service.call_procedure(
        StoredProcedures.FILTER_AUDIT_LOG, audit_list_params(action, actor, page_number, page_size),
    ))
    return {"total_records": total, "page_number": page_number, "page_size": page_size, "data": rows}


@router.get(
    "/metrics",
    summary="Chat quality and health metrics",
    description="Turns, errors, latency, and thumbs up/down over the last `days` days.",
)
async def get_metrics(db_service: DbDep, days: int = Query(7, ge=1, le=365)) -> dict:
    result = await db_service.call_procedure(StoredProcedures.CHAT_METRICS, [days])
    return metrics_report(days, dict(result[0][0]) if result and result[0] else {})


@router.get(
    "/chat-trace/{history_id}",
    summary="Why a chat turn went the way it did",
    description="The question, answer, queries searched, passages retrieved, outcome, and any feedback on it.",
)
async def get_chat_trace(history_id: str, db_service: DbDep) -> dict:
    result = await db_service.call_procedure(StoredProcedures.GET_CHATBOT_TRACE, [history_id])
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Chat turn {history_id} not found.")
    row = dict(rows[0])
    if isinstance(row.get("trace"), str):
        with contextlib.suppress(ValueError):
            row["trace"] = json.loads(row["trace"])
    return row


@router.post(
    "/purge",
    summary="Apply the retention settings now",
    description="Deletes audit-log and chat-trace rows older than AUDIT_RETENTION_DAYS / TRACE_RETENTION_DAYS.",
)
async def purge(db_service: DbDep, current_user: CurrentUserDep, settings: Annotated[Settings, Depends(get_settings)]) -> dict:
    removed = await purge_old_rows(db_service, settings)
    await record_audit(db_service, current_user.email, ACTION_AUDIT_PURGE, detail=removed)
    return removed


@router.post(
    "/versions/sync",
    summary="Bring every document's versions up to date",
    description="Re-elects the latest version of every document and pushes it onto the chunks.",
)
async def sync_versions(
    db_service: DbDep, current_user: CurrentUserDep, settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    report = await sync_all(db_service, settings)
    await record_audit(db_service, current_user.email, ACTION_VERSIONS_SYNC, detail=report)
    return report


@router.post(
    "/files/backfill-hashes",
    summary="Hash files uploaded before duplicate detection",
    description="Reads each unhashed file from the store and records its SHA-256. Safe to run again.",
)
async def backfill_hashes(
    db_service: DbDep, current_user: CurrentUserDep,
    storage: Annotated[FileStorageService, Depends(get_file_storage_service)],
) -> dict:
    report = await backfill_content_hashes(db_service, storage)
    await record_audit(
        db_service, current_user.email, ACTION_HASH_BACKFILL,
        detail={key: value for key, value in report.items() if key != "unreadable"},
    )
    return report


@router.get(
    "/chat-trace/{history_id}/passages",
    summary="Exact chunks retrieved for a chat turn",
    description="All vector-search hits split into 'retrieved' and 'reranked' (what the LLM saw).",
)
async def get_chat_passages(history_id: str, db_service: DbDep) -> dict:
    result = await db_service.call_procedure(StoredProcedures.GET_CHATBOT_TRACE, [history_id])
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Chat turn {history_id} not found.")
    row = dict(rows[0])
    trace: dict = {}
    if isinstance(row.get("trace"), str):
        with contextlib.suppress(ValueError):
            trace = json.loads(row["trace"])

    def _fmt(hits: list | None) -> list:
        if not hits:
            return []
        return [
            {
                "file": h.get("file"),
                "page": h.get("page"),
                "score": h.get("score"),
                "text": h.get("text") or "(no text stored — upgrade and re-ask to capture)",
            }
            for h in hits
        ]

    return {
        "history_id": history_id,
        "language": trace.get("language"),
        "ar_primary": trace.get("ar_primary"),
        "queries": trace.get("queries", []),
        "retrieved_count": len(trace.get("retrieved") or []),
        "reranked_count": len(trace.get("reranked") or []),
        "retrieved": _fmt(trace.get("retrieved")),
        "reranked": _fmt(trace.get("reranked")),
        "note": "reranked = passages that reached the answer prompt. If the answer is wrong, look at reranked first.",
    }


@router.get(
    "/files/{file_id}/mongo-status",
    summary="MongoDB chunk counts across all collections for a file",
    description=(
        "Scans all 6 language collections (active + disabled for en/ar/mixed) and returns "
        "chunk counts per collection for this file's vector_store_file_id. "
        "Use this to diagnose orphaned chunks when delete/status-change appears not to work."
    ),
    dependencies=[Depends(require_admin)],
)
async def get_file_mongo_status(
    file_id: int,
    db_service: DbDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    from app.services.terminology_store import _get_db

    result = await db_service.call_procedure(
        StoredProcedures.FILTER_FILES, [file_id, None, None, None, 1, 1]
    )
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"File {file_id} not found.")
    row = rows[0]
    vsid = row.get("vector_store_file_id")
    lang = str(row.get("document_language") or "en").lower()
    is_active = bool(row.get("is_active", True))

    if not vsid:
        return {
            "file_id": file_id,
            "vector_store_file_id": None,
            "sql_language": lang,
            "sql_is_active": is_active,
            "collections": {},
            "total_chunks": 0,
            "note": "vector_store_file_id is NULL — file was never indexed or indexing failed before saving the ID.",
        }

    _, db = _get_db(settings)
    if db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "MongoDB not configured.")

    collections = {}
    total = 0
    for _lang in ("en", "ar", "mixed"):
        for col in (collection_name_for(_lang, settings), disabled_collection_name_for(_lang, settings)):
            count = await db[col].count_documents({"metadata.source_file_id": vsid})
            if count:
                collections[col] = count
                total += count

    return {
        "file_id": file_id,
        "vector_store_file_id": vsid,
        "sql_language": lang,
        "sql_is_active": is_active,
        "collections": collections,
        "total_chunks": total,
        "note": (
            "Collections with 0 chunks are omitted. "
            "If total_chunks > 0 and you just deleted this file, re-run DELETE — "
            "the new code scans all collections."
        ) if total else "No chunks found in any collection for this vector_store_file_id.",
    }


@router.get(
    "/files/{file_id}/chunks",
    summary="Inspect indexed chunks for a file",
    description="Returns the first `limit` text chunks stored in MongoDB for this file (scans all collections).",
)
async def get_file_chunks(
    file_id: int,
    db_service: DbDep,
    settings: Annotated[Settings, Depends(get_settings)],
    limit: int = Query(10, ge=1, le=100),
) -> dict:
    from app.services.terminology_store import _get_db

    result = await db_service.call_procedure(
        StoredProcedures.FILTER_FILES, [file_id, None, None, None, 1, 1]
    )
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"File {file_id} not found.")
    row = rows[0]
    vsid = row.get("vector_store_file_id")
    lang = str(row.get("document_language") or "en").lower()

    if not vsid:
        return {
            "file_id": file_id, "language": lang,
            "vector_store_file_id": None, "chunk_count": 0, "chunks": [],
            "note": "File has not been indexed yet (vector_store_file_id is null).",
        }

    _, db = _get_db(settings)
    if db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "MongoDB not configured.")

    # Scan all 6 collections — the SQL language may not match where chunks landed.
    all_docs: list[dict] = []
    total = 0
    found_in: list[str] = []
    for _lang in ("en", "ar", "mixed"):
        for col in (collection_name_for(_lang, settings), disabled_collection_name_for(_lang, settings)):
            coll = db[col]
            count = await coll.count_documents({"metadata.source_file_id": vsid})
            if count:
                total += count
                found_in.append(f"{col}({count})")
                remaining = limit - len(all_docs)
                if remaining > 0:
                    batch = await coll.find(
                        {"metadata.source_file_id": vsid},
                        {"textContent": 1, "metadata": 1, "_id": 0},
                    ).limit(remaining).to_list(length=remaining)
                    for d in batch:
                        d["_collection"] = col
                    all_docs.extend(batch)

    return {
        "file_id": file_id,
        "language": lang,
        "vector_store_file_id": vsid,
        "chunk_count": total,
        "found_in_collections": found_in,
        "chunks_returned": len(all_docs),
        "chunks": [
            {
                "collection": d.get("_collection"),
                "text_preview": (d.get("textContent") or "")[:300],
                "isactive": (d.get("metadata") or {}).get("isactive"),
                "is_latest": (d.get("metadata") or {}).get("is_latest"),
            }
            for d in all_docs
        ],
    }


@router.get(
    "/files/{file_id}/terminology",
    summary="Inspect extracted Arabic terminology for a file",
    description="Arabic framework terms extracted from this file and stored in the terminology collection.",
)
async def get_file_terminology(
    file_id: int,
    db_service: DbDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    from app.services.terminology_store import _get_db

    result = await db_service.call_procedure(
        StoredProcedures.FILTER_FILES, [file_id, None, None, None, 1, 1]
    )
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"File {file_id} not found.")
    row = rows[0]
    vsid = row.get("vector_store_file_id")

    _, db = _get_db(settings)
    if db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "MongoDB not configured.")

    doc = await db[settings.MONGODB_TERMINOLOGY_COLLECTION_NAME].find_one(
        {"file_id": str(file_id)}, {"_id": 0}
    )
    return {
        "file_id": file_id,
        "file_name": row.get("name"),
        "vector_store_file_id": vsid,
        "terminology_found": doc is not None,
        "term_count": len(doc.get("terms") or []) if doc else 0,
        "terms": doc.get("terms") or [] if doc else [],
        "updated_at": str(doc.get("updated_at", "")) if doc else None,
        "trigger_command": (
            f"POST /internal/terminology/extract/{file_id}"
            f"?lang={str(row.get('document_language') or 'ar')}"
            + (f"&vsid={vsid}" if vsid else "")
            + "  (header: x-internal-token: <INTERNAL_API_SECRET>)"
        ),
    }


async def purge_old_rows(db_service: DatabaseService, settings: Settings) -> dict:
    result = await db_service.call_procedure(
        StoredProcedures.PURGE_AUDIT_AND_TRACE, [settings.AUDIT_RETENTION_DAYS, settings.TRACE_RETENTION_DAYS],
    )
    return dict(result[0][0]) if result and result[0] else {"audit_rows_removed": 0, "trace_rows_removed": 0}
