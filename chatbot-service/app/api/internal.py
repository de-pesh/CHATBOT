"""Internal endpoints called by other in-cluster components, not by the browser.

Protected by INTERNAL_API_SECRET via the x-internal-token header. The secret
is shared between chatbot-service and kb-worker; external callers that reach
port 8000 through the public Route cannot call these endpoints without it.
"""
import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)
router = APIRouter()

_background_tasks: set[asyncio.Task] = set()


def _bg(task: asyncio.Task) -> asyncio.Task:
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _require_internal_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Rejects callers that do not present the correct x-internal-token."""
    secret = getattr(settings, "INTERNAL_API_SECRET", None)
    if secret is None:
        return  # secret not configured — treat as open (dev without secrets)
    provided = request.headers.get("x-internal-token", "")
    if provided != secret.get_secret_value():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid internal token.",
        )


@router.post("/catalog/refresh", dependencies=[Depends(_require_internal_token)])
async def catalog_refresh(request: Request):
    """Ask the service to refresh the knowledge-base catalog descriptions.

    Fire-and-forget: returns immediately so the caller's HTTP call does not block.
    """
    catalog = getattr(request.app.state, "kb_catalog", None)
    if catalog is None:
        logger.warning("[internal] catalog/refresh called but no catalog is running.")
        return {"ok": False, "reason": "no catalog"}
    _bg(asyncio.create_task(catalog.refresh()))
    return {"ok": True}


@router.post("/terminology/extract/{file_id}", dependencies=[Depends(_require_internal_token)])
async def terminology_extract(
    file_id: int, request: Request, settings: Settings = Depends(get_settings),
    lang: str = "ar", vsid: str | None = None,
):
    """Build (or rebuild) the Arabic terminology dictionary for one file.

    Called after an Arabic or mixed document finishes indexing.
    `lang` selects the collection: 'ar' → Arabic collection, 'mixed' → mixed collection.
    `vsid` is the vector_store_file_id UUID stored as metadata.source_file_id in MongoDB chunks.
    Fire-and-forget: returns immediately; extraction runs in the background.
    """
    _bg(asyncio.create_task(_run_terminology_extract(file_id, request, settings, lang=lang, vsid=vsid)))
    return {"ok": True}


@router.post("/summary/generate/{file_id}", dependencies=[Depends(_require_internal_token)])
async def summary_generate(
    file_id: int, request: Request, settings: Settings = Depends(get_settings),
    vsid: str | None = None, lang: str = "en",
):
    """Generate and store a dense inventory summary chunk for one file.

    Called after indexing completes (for any language). The summary chunk is
    embedded and written into the same vector-store collection as the file's
    regular chunks, sharing their source_file_id so it is auto-deleted with the
    document. Fire-and-forget: returns immediately.
    """
    _bg(asyncio.create_task(_run_summary_generate(file_id, request, settings, vsid=vsid, lang=lang)))
    return {"ok": True}


async def _run_summary_generate(
    file_id: int, request: Request, settings: Settings,
    vsid: str | None = None, lang: str = "en",
) -> None:
    from app.ingestion.indexing.summarizer import summarize_sections
    from app.services.llm.chat_llm import ChatLLM

    try:
        chat_model = getattr(request.app.state, "chat_model", None)
        task_clients = getattr(request.app.state, "task_clients", {})
        if chat_model is None:
            logger.warning("[summary] chat_model unavailable; skipping file %s.", file_id)
            return

        if lang == "ar":
            collection_name = settings.MONGODB_COLLECTION_NAME_AR
        elif lang == "mixed":
            collection_name = settings.MONGODB_COLLECTION_NAME_MIXED
        else:
            collection_name = settings.MONGODB_COLLECTION_NAME

        search_runtime = getattr(request.app.state, "search_runtime", None)
        if search_runtime is None:
            logger.warning("[summary] search_runtime unavailable; skipping file %s.", file_id)
            return

        source_id = vsid if vsid else str(file_id)
        store = await search_runtime.store()

        docs = await store.fetch_chunks_for_version(source_id, collection_name=collection_name, limit=500)
        # Exclude synthetic chunks — only summarize the real extracted text.
        docs = [
            d for d in docs
            if (d.get("metadata") or {}).get("chunk_type") not in ("aggregate_summary", "section_summary")
        ]

        if not docs:
            logger.info("[summary] No chunks for file %s (vsid=%s); skipping.", file_id, source_id)
            return

        file_name = (docs[0].get("metadata") or {}).get("file_name", f"file_{file_id}")

        chat_llm = ChatLLM(chat_model=chat_model, task_clients=task_clients)
        max_chars = settings.SUMMARY_SECTION_MAX_CHARS
        min_chunks = settings.SUMMARY_SECTION_MIN_CHUNKS

        section_chunks = await summarize_sections(
            docs, file_name, chat_llm,
            max_chars_per_section=max_chars,
            min_chunks_per_section=min_chunks,
        )

        if not section_chunks:
            logger.info("[summary] No section summaries generated for file %s.", file_id)
            return

        # Embed all section summaries and write in one batch.
        to_insert = []
        for chunk in section_chunks:
            text = chunk["textContent"]
            vector = await asyncio.to_thread(search_runtime.embedding.generate_embeddings, text)
            vector_list = vector.tolist() if hasattr(vector, "tolist") else list(vector)
            to_insert.append({
                **chunk,
                "vectorContent": vector_list,
                "embeddingModel": search_runtime.embedding.model_id,
            })

        await store.insert_data(to_insert, collection_name=collection_name)
        logger.info(
            "[summary] Stored %d section summary chunk(s) for file %s (vsid=%s).",
            len(to_insert), file_id, source_id,
        )

    except Exception:
        logger.exception("[summary] Summary generation failed for file %s.", file_id)


async def _run_terminology_extract(file_id: int, request: Request, settings: Settings, lang: str = "ar", vsid: str | None = None) -> None:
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

        collection_name = settings.MONGODB_COLLECTION_NAME_MIXED if lang == "mixed" else settings.MONGODB_COLLECTION_NAME_AR
        coll = db[collection_name]
        source_id = vsid if vsid else str(file_id)
        docs = await coll.find(
            {"metadata.source_file_id": source_id, "metadata.isactive": True},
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
