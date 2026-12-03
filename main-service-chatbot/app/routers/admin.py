"""Administrator-only views over what the service has been doing: the audit trail, the metrics over chat
turns, the trace of one turn, and retention. All of it reads what scripts/mssql/09_audit_trace_hash.sql stores."""
import contextlib
import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import Settings, get_settings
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
from app.config import collection_name_for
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
    description="Who uploaded, deleted or was refused what, newest first. Filter by action (file_upload, "
                "file_delete, file_duplicate, audit_purge) or actor (an email).",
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
    description="Turns, errors, how many were answered, stopped by the evidence gate or small talk, latency, "
                "thumbs up/down and grounding verdicts over the last `days` days.",
)
async def get_metrics(db_service: DbDep, days: int = Query(7, ge=1, le=365)) -> dict:
    result = await db_service.call_procedure(StoredProcedures.CHAT_METRICS, [days])
    return metrics_report(days, dict(result[0][0]) if result and result[0] else {})


@router.get(
    "/chat-trace/{history_id}",
    summary="Why a chat turn went the way it did",
    description="The question, the answer, the queries searched, the passages retrieved and kept after the "
                "rerank, the outcome, the model and configuration version, and any feedback on it.",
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
    description="Deletes audit-log and chat-trace rows older than AUDIT_RETENTION_DAYS / TRACE_RETENTION_DAYS "
                "(0 keeps that table). Also runs once at startup.",
)
async def purge(db_service: DbDep, current_user: CurrentUserDep, settings: Annotated[Settings, Depends(get_settings)]) -> dict:
    removed = await purge_old_rows(db_service, settings)
    await record_audit(db_service, current_user.email, ACTION_AUDIT_PURGE, detail=removed)
    return removed


@router.post(
    "/versions/sync",
    summary="Bring every document's versions up to date",
    description="Gives files uploaded before versioning their document key and version number (oldest first), then "
                "re-elects the latest version of every document and pushes it onto the chunks. Safe to run any time; "
                "run it once after upgrading, and to repair a document whose latest version looks wrong.",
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
    description="Files uploaded before content hashing have no hash, so re-uploading one of them is not refused as a "
                "duplicate. This reads each such file from the store and records its hash. Safe to run again; a file "
                "that cannot be read is listed and retried next time.",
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
    description=(
        "Shows the text of every chunk retrieved from MongoDB for this turn, "
        "split into 'retrieved' (all vector-search hits) and 'reranked' (what survived to the answer prompt). "
        "Use this to audit why an answer was wrong: wrong terminology, hallucinated content, or the wrong document."
    ),
)
async def get_chat_passages(history_id: str, db_service: DbDep) -> dict:
    result = await db_service.call_procedure(StoredProcedures.GET_CHATBOT_TRACE, [history_id])
    rows = result[0] if result else []
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Chat turn {history_id} not found.")
    row = dict(rows[0])
    trace: dict = {}
    if isinstance(row.get("trace"), str):
        import contextlib, json as _json
        with contextlib.suppress(ValueError):
            trace = _json.loads(row["trace"])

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
        "note": (
            "reranked = passages that reached the answer prompt. "
            "If the answer is wrong, look at reranked first — that is what the LLM saw."
        ),
    }


@router.get(
    "/files/{file_id}/chunks",
    summary="Inspect indexed chunks for a file",
    description=(
        "Returns the first `limit` text chunks stored in MongoDB for this file, "
        "so you can verify what content was actually indexed. "
        "Use this to debug retrieval issues or confirm an Arabic document's chunks landed "
        "in the correct collection."
    ),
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
    collection = collection_name_for(lang, settings)

    if not vsid:
        return {"file_id": file_id, "language": lang, "collection": collection,
                "vector_store_file_id": None, "chunk_count": 0, "chunks": [],
                "note": "File has not been indexed yet (vector_store_file_id is null)."}

    _, db = _get_db(settings)
    if db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "MongoDB not configured.")

    coll = db[collection]
    docs = await coll.find(
        {"metadata.source_file_id": vsid},
        {"textContent": 1, "metadata.source_file_id": 1, "metadata.file_name": 1,
         "metadata.isactive": 1, "metadata.is_latest": 1, "_id": 0},
    ).limit(limit).to_list(length=limit)

    total = await coll.count_documents({"metadata.source_file_id": vsid})

    return {
        "file_id": file_id,
        "language": lang,
        "collection": collection,
        "vector_store_file_id": vsid,
        "chunk_count": total,
        "chunks_returned": len(docs),
        "chunks": [
            {
                "text_preview": (d.get("textContent") or "")[:300],
                "isactive": (d.get("metadata") or {}).get("isactive"),
                "is_latest": (d.get("metadata") or {}).get("is_latest"),
            }
            for d in docs
        ],
    }


@router.get(
    "/files/{file_id}/terminology",
    summary="Inspect extracted Arabic terminology for a file",
    description=(
        "Returns the Arabic framework terms extracted from this file and stored in the "
        "terminology collection. An empty list means extraction has not run yet or found nothing — "
        "trigger it with POST /internal/terminology/extract/{file_id}?lang=ar&vsid={vector_store_file_id}."
    ),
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
        ),
    }


async def purge_old_rows(db_service: DatabaseService, settings: Settings) -> dict:
    """{audit_rows_removed, trace_rows_removed} after deleting what the retention settings say to."""
    result = await db_service.call_procedure(
        StoredProcedures.PURGE_AUDIT_AND_TRACE, [settings.AUDIT_RETENTION_DAYS, settings.TRACE_RETENTION_DAYS],
    )
    return dict(result[0][0]) if result and result[0] else {"audit_rows_removed": 0, "trace_rows_removed": 0}
