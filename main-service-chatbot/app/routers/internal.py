"""Internal endpoints called by other services, not by the browser.

These are not authenticated: they are only reachable from within the cluster
(the parsing-indexing-service worker calls /internal/catalog/refresh after
each successful ingest). Do not expose them on a public route.
"""
import asyncio
import logging

from fastapi import APIRouter, Depends, Request

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/catalog/refresh")
async def catalog_refresh(request: Request):
    """Ask main-service to refresh the knowledge-base catalog descriptions.

    Fire-and-forget: the worker does not wait for the refresh to complete.
    Returns immediately so the worker's HTTP call does not block.
    """
    catalog = getattr(request.app.state, "kb_catalog", None)
    if catalog is None:
        logger.warning("[internal] catalog/refresh called but no catalog is running.")
        return {"ok": False, "reason": "no catalog"}
    asyncio.create_task(catalog.refresh())
    return {"ok": True}


@router.post("/terminology/extract/{file_id}")
async def terminology_extract(
    file_id: int, request: Request, settings: Settings = Depends(get_settings),
    lang: str = "ar", vsid: str | None = None,
):
    """Build (or rebuild) the Arabic terminology dictionary for one file.

    Called by the kb-worker after an Arabic or mixed document finishes indexing.
    `lang` selects which collection to fetch chunks from: 'ar' → Arabic collection,
    'mixed' → mixed collection.
    `vsid` is the vector_store_file_id (UUID) stored as metadata.source_file_id in
    MongoDB chunks. Required for the query to find chunks — MongoDB chunks store the
    UUID minted by the indexer, not the SQL file_id integer.
    Fire-and-forget: returns immediately; extraction runs in the background.
    """
    asyncio.create_task(_run_terminology_extract(file_id, request, settings, lang=lang, vsid=vsid))
    return {"ok": True}


async def _run_terminology_extract(file_id: int, request: Request, settings: Settings, lang: str = "ar", vsid: str | None = None) -> None:
    """Background task: load Arabic chunks from MongoDB, extract terms via LLM, store them."""
    from app.logic.terminology_extraction import extract_terms
    from app.services.llm.chat_llm import ChatLLM
    from app.services.terminology_store import _get_db, save_terms

    try:
        chat_model = getattr(request.app.state, "chat_model", None)
        task_clients = getattr(request.app.state, "task_clients", {})
        if chat_model is None:
            logger.warning("[terminology] chat_model unavailable; skipping file %s.", file_id)
            return

        _, db = _get_db(settings)
        if db is None:
            logger.warning("[terminology] MongoDB not configured; skipping file %s.", file_id)
            return

        # Route to the collection the file was indexed into.
        collection_name = settings.MONGODB_COLLECTION_NAME_MIXED if lang == "mixed" else settings.MONGODB_COLLECTION_NAME_AR
        coll = db[collection_name]
        # MongoDB chunks store the UUID minted by index_handler as metadata.source_file_id,
        # not the SQL integer file_id — query by vsid when available, fall back to str(file_id)
        # only for manual calls where the UUID is not known.
        source_id = vsid if vsid else str(file_id)
        docs = await coll.find(
            {"metadata.source_file_id": source_id},
            {"textContent": 1, "metadata.file_name": 1, "_id": 0},
        ).to_list(length=80)

        if not docs:
            logger.info("[terminology] No Arabic chunks found for file %s; nothing to extract.", file_id)
            return

        file_name = (docs[0].get("metadata") or {}).get("file_name", f"file_{file_id}")
        chunks_text = "\n\n".join(d.get("textContent") or "" for d in docs)

        chat_llm = ChatLLM(chat_model=chat_model, task_clients=task_clients)
        terms = await extract_terms(chunks_text, chat_llm)

        if terms:
            await save_terms(settings, file_id, file_name, terms)
            logger.info("[terminology] Saved %d terms for file %s.", len(terms), file_id)
        else:
            logger.info("[terminology] No terms extracted for file %s.", file_id)
    except Exception:
        logger.exception("[terminology] Extraction failed for file %s.", file_id)
