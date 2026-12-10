"""The FastAPI `lifespan`: brings up the backing services and model clients at startup and tears them down in reverse."""
import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.config import Settings, get_settings
from app.logic.llm_models import HELPER_ROLES, helper_model_names, reasoning_efforts
from app.observability import apply_log_levels
from app.api.admin import purge_old_rows
from app.services.db.database_factory import create_database_service
from app.services.db.schema_migrator import SchemaError, ensure_schema
from app.services.kb.kb_catalog import KbCatalog, make_describer
from app.services.llm.chat_llm import ChatLLM
from app.services.llm.chat_llm_factory import (
    chat_llm_accepts_reasoning_effort,
    chat_llm_endpoint,
    chat_llm_model_name,
    create_chat_model,
    resolve_llm_type,
)
from app.services.queue.queue_factory import create_queue_service
from app.services.storage.storage_factory import create_storage_service
from app.worker.recovery import recover_stuck_files
from app.services.vector.search_runtime import create_search_runtime, keep_search_warm
from app.services.vector.mongo_service import MongoEmbeddingStore

logger = logging.getLogger("app")


def _llm_http_client(settings: Settings) -> httpx.AsyncClient | None:
    """One HTTP client for every model call, or None to leave the SDK's own.

    The SDK's default client drops a connection after 5 seconds idle, so between
    chat turns every call opened a new one: a TCP and TLS handshake, about a
    second on a 400 ms round trip, and it landed on the critical path twice per
    turn (the first helper call, and the answer, which had a client of its own).
    Sharing one client with a long keep-alive, and keeping a few connections
    open with `_keep_llm_connections_warm`, takes that off the turn.
    """
    if settings.LLM_WARM_CONNECTIONS <= 0:
        return None
    return httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=settings.LLM_HTTP_MAX_CONNECTIONS,
            max_keepalive_connections=settings.LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=settings.LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS,
        ),
        timeout=httpx.Timeout(
            settings.LLM_HTTP_TIMEOUT_SECONDS, connect=settings.LLM_HTTP_CONNECT_TIMEOUT_SECONDS,
        ),
    )


async def _keep_llm_connections_warm(
    client: httpx.AsyncClient, url: str, connections: int, ping_interval: float,
) -> None:
    """Holds `connections` connections to the model endpoint open between turns."""
    while True:
        try:
            await asyncio.gather(*(client.get(url) for _ in range(connections)))
        except Exception as e:
            logger.debug("LLM connection keep-alive failed (%s); the next call will reconnect.", e)
        await asyncio.sleep(ping_interval)


def _load_settings() -> Settings:
    try:
        settings = get_settings()
    except Exception as e:
        logger.exception("CRITICAL: Failed to load settings during application startup!")
        raise RuntimeError(f"Failed to load application settings: {e}") from e
    apply_log_levels(settings)
    logger.info("Using the following settings:\n" + "\n".join(f"  - {key}: {getattr(settings, key)}" for key in Settings.model_fields))
    return settings


async def _apply_schema(settings: Settings) -> None:
    """Creates the database and applies pending scripts before the connection pool."""
    if not settings.AUTO_APPLY_SCHEMA:
        logger.info("Schema auto-apply skipped (AUTO_APPLY_SCHEMA=False).")
        return
    try:
        await asyncio.to_thread(
            ensure_schema, settings.DB_CONNECTION_STRING.get_secret_value(),
            login_timeout_seconds=settings.DB_LOGIN_TIMEOUT_SECONDS,
            lock_timeout_seconds=settings.SCHEMA_LOCK_TIMEOUT_SECONDS,
            tls_ca_file=settings.DB_TLS_CA_FILE,
        )
    except SchemaError as e:
        logger.error("Database schema could not be applied: %s", e)
        raise RuntimeError(f"Database schema could not be applied: {e}") from e


async def _purge_old_rows(db_service, settings: Settings) -> None:
    """Applies AUDIT_RETENTION_DAYS / TRACE_RETENTION_DAYS once at startup."""
    try:
        removed = await purge_old_rows(db_service, settings)
        if any(removed.values()):
            logger.info("Retention purge removed %s.", removed)
    except Exception:
        logger.warning("Retention purge failed; leaving the audit and trace rows as they are.", exc_info=True)


async def _ingest_recovery_loop(db_service, queue, settings: Settings) -> None:
    interval = settings.INGEST_RECOVERY_INTERVAL_SECONDS
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            n = await recover_stuck_files(db_service, queue, settings)
            if n:
                logger.info("Ingest recovery: requeued %d stuck file(s).", n)
        except Exception:
            logger.warning("Ingest recovery loop error.", exc_info=True)


async def _started(service):
    await service.initialize()
    return service


def _build_helper_clients(settings: Settings, http_client: httpx.AsyncClient | None) -> tuple[dict, dict]:
    """({role: client} for each helper role with a model of its own, {role: model name or None})."""
    names = helper_model_names({role: getattr(settings, f"LLM_{role.upper()}_MODEL") for role in HELPER_ROLES}, settings.LLM_HELPER_MODEL)
    built: dict = {}
    clients: dict = {}
    for role, name in names.items():
        if name is None:
            continue
        if name not in built:
            try:
                built[name] = create_chat_model(settings, model=name, http_client=http_client)
            except Exception:
                logger.exception("Model %r is unavailable; the steps using it fall back to the main model.", name)
                built[name] = None
        if built[name] is not None:
            clients[role] = built[name]
    return clients, names


def start_llm(app: FastAPI, settings: Settings) -> tuple[httpx.AsyncClient | None, asyncio.Task | None]:
    """Puts the model clients on app.state, where services.llm.chat_llm.get_chat_llm reads them."""
    http_client = _llm_http_client(settings)
    app.state.chat_model = create_chat_model(settings, http_client=http_client)

    warmer = None
    endpoint = chat_llm_endpoint(settings)
    if http_client is not None and endpoint:
        warmer = asyncio.create_task(_keep_llm_connections_warm(
            http_client, endpoint, settings.LLM_WARM_CONNECTIONS, ping_interval=settings.LLM_WARM_PING_INTERVAL_SECONDS,
        ))

    app.state.task_clients, names = _build_helper_clients(settings, http_client)
    app.state.fallback_model = None
    if (settings.LLM_FALLBACK_MODEL or "").strip():
        try:
            app.state.fallback_model = create_chat_model(settings, model=settings.LLM_FALLBACK_MODEL.strip(), http_client=http_client)
        except Exception:
            logger.exception("LLM_FALLBACK_MODEL %r is unavailable; answers have no fallback.", settings.LLM_FALLBACK_MODEL)
    logger.info(
        "LLM models: backend=%s answer=%s %s",
        resolve_llm_type(settings), chat_llm_model_name(settings),
        " ".join(f"{role}={names[role] or 'main'}" for role in HELPER_ROLES),
    )
    accepted = chat_llm_accepts_reasoning_effort(settings)
    app.state.helper_reasoning_effort, app.state.answer_reasoning_effort = reasoning_efforts(
        settings.LLM_AUX_REASONING_EFFORT, settings.LLM_ANSWER_REASONING_EFFORT, accepted,
    )
    if not accepted and (settings.LLM_AUX_REASONING_EFFORT or settings.LLM_ANSWER_REASONING_EFFORT):
        logger.info("LLM_TYPE=%s takes no reasoning_effort; LLM_*_REASONING_EFFORT is ignored.", resolve_llm_type(settings))
    return http_client, warmer


def start_catalog(app: FastAPI, settings: Settings, storage, db_service) -> None:
    """The knowledge-base catalog: what the bot can say it knows."""
    describer = make_describer(ChatLLM(
        chat_model=app.state.chat_model,
        task_clients=app.state.task_clients,
        helper_reasoning_effort=app.state.helper_reasoning_effort,
    ))
    app.state.kb_catalog = KbCatalog(storage, db_service, describer, settings)
    app.state.kb_catalog_task = asyncio.create_task(app.state.kb_catalog.refresh())


async def _ensure_mongo_indices(runtime, settings: Settings) -> None:
    """Create the neighbour_lookup compound index on all three collections at startup.

    Without this, fetch_neighbours does a collection scan on existing collections
    (the index is otherwise only created during ingestion of a new file). Runs as a
    background task so it does not delay startup; a failure is logged and ignored.
    """
    try:
        store = await runtime.store()
        if not isinstance(store, MongoEmbeddingStore):
            return
        for coll in [
            settings.MONGODB_COLLECTION_NAME,
            settings.MONGODB_COLLECTION_NAME_AR,
            settings.MONGODB_COLLECTION_NAME_MIXED,
        ]:
            await store.create_vector_index(collection_name=coll)
        logger.info("MongoDB neighbour_lookup index ensured on all collections.")
    except Exception:
        logger.warning("Could not ensure MongoDB indices at startup; neighbour expansion may be slow.", exc_info=True)


def _start_search(app: FastAPI, settings: Settings) -> tuple[asyncio.Task | None, asyncio.Task]:
    app.state.search_runtime = create_search_runtime(settings)
    index_task = asyncio.create_task(_ensure_mongo_indices(app.state.search_runtime, settings))
    if settings.SEARCH_WARMUP_SECONDS <= 0:
        return None, index_task
    return asyncio.create_task(keep_search_warm(
        app.state.search_runtime, settings.MONGODB_COLLECTION_NAME, settings.SEARCH_WARMUP_SECONDS,
    )), index_task


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown of the application."""
    settings = _load_settings()
    await _apply_schema(settings)

    db_service = app.state.db_service = await _started(create_database_service(settings))
    storage = app.state.file_storage_service = await _started(create_storage_service(settings))
    queue = app.state.redis_chatbot_queue = await _started(create_queue_service(settings))

    from app.logic.prompt_registry import load_overrides_from_db
    await load_overrides_from_db(db_service)

    llm_http_client, llm_warmer = start_llm(app, settings)
    start_catalog(app, settings, storage, db_service)
    search_warmer, _index_task = _start_search(app, settings)
    await _purge_old_rows(db_service, settings)

    # Startup sweep: requeue files left stuck from a previous worker crash or deploy.
    try:
        n = await recover_stuck_files(db_service, queue, settings)
        if n:
            logger.warning("Startup ingest recovery: requeued %d stuck file(s).", n)
    except Exception:
        logger.warning("Startup ingest recovery failed; files may still be stuck.", exc_info=True)

    recovery_task = asyncio.create_task(_ingest_recovery_loop(db_service, queue, settings))

    logger.info("Chatbot service ready. Run the ingest worker with: python -m app.worker.run")

    yield

    logger.info("Application shutdown...")
    recovery_task.cancel()
    catalog_task = getattr(app.state, "kb_catalog_task", None)
    if catalog_task is not None and not catalog_task.done():
        catalog_task.cancel()
    if search_warmer is not None:
        search_warmer.cancel()
    await app.state.search_runtime.close()
    if llm_warmer is not None:
        llm_warmer.cancel()
    if llm_http_client is not None:
        await llm_http_client.aclose()
    await queue.close()
    await storage.close()
    await db_service.close()
    logger.info("Application shutdown complete.")
