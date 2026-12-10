"""Simple MongoDB store for Arabic framework terminology dictionaries.

Each Arabic document contributes one entry (keyed by file_id). At translation
time all entries are merged into a single glossary and injected into the prompt.
"""
import logging
import time
from datetime import datetime, timezone

import motor.motor_asyncio

from app.config import Settings

logger = logging.getLogger(__name__)

# One shared client per process — Motor uses a connection pool internally;
# creating a new client per call would spin up a separate pool each time.
_client: motor.motor_asyncio.AsyncIOMotorClient | None = None
_client_uri: str | None = None

# In-process cache: (terms_list, loaded_at). Avoids a MongoDB round-trip on every
# Arabic fallback turn and every translate call within the same pod. TTL is short
# so a newly indexed Arabic file's terms are visible within a minute.
_terms_cache: tuple[list[str], float] | None = None
_TERMS_CACHE_TTL = 60.0  # seconds


def _get_db(settings: Settings):
    """Returns (client, db) using a module-level cached client, or (None, None) if MongoDB is not configured."""
    global _client, _client_uri
    uri = settings.MONGO_CONNECTION_STRING.get_secret_value() if settings.MONGO_CONNECTION_STRING else None
    db_name = settings.MONGO_DATABASE_NAME
    if not uri or not db_name:
        return None, None
    if _client is None or _client_uri != uri:
        _client = motor.motor_asyncio.AsyncIOMotorClient(
            uri, serverSelectionTimeoutMS=settings.MONGO_SERVER_SELECTION_TIMEOUT_MS
        )
        _client_uri = uri
    return _client, _client[db_name]


async def save_terms(settings: Settings, file_id, file_name: str, terms: list[str]) -> None:
    """Upsert the terminology for one file (replace on reindex)."""
    if not terms:
        return
    _, db = _get_db(settings)
    if db is None:
        logger.warning("MongoDB not configured; skipping terminology save.")
        return
    try:
        await db[settings.MONGODB_TERMINOLOGY_COLLECTION_NAME].replace_one(
            {"file_id": str(file_id)},
            {
                "file_id": str(file_id),
                "file_name": file_name,
                "terms": terms,
                "updated_at": datetime.now(timezone.utc),
            },
            upsert=True,
        )
        logger.info("Saved %d Arabic terms for file %s (%s).", len(terms), file_id, file_name)
    except Exception as e:
        logger.warning("Could not save terminology for file %s: %s", file_id, e)


async def delete_terms(settings: Settings, file_id) -> None:
    """Remove terminology when a file is deleted."""
    _, db = _get_db(settings)
    if db is None:
        return
    try:
        await db[settings.MONGODB_TERMINOLOGY_COLLECTION_NAME].delete_one({"file_id": str(file_id)})
        logger.info("Deleted Arabic terms for file %s.", file_id)
    except Exception as e:
        logger.warning("Could not delete terminology for file %s: %s", file_id, e)


async def load_all_terms(settings: Settings) -> list[str]:
    """Return all Arabic terms across every document as a deduplicated flat list.

    Results are cached in-process for TERMS_CACHE_TTL seconds so repeated calls
    within the same turn (answer step + translate step) hit MongoDB at most once.

    Returns [] when MongoDB is not configured or the query fails — the translate
    step falls back to framework-quality Arabic instructions without a glossary.
    """
    global _terms_cache
    if _terms_cache is not None:
        cached_terms, loaded_at = _terms_cache
        if time.monotonic() - loaded_at < _TERMS_CACHE_TTL:
            return cached_terms

    _, db = _get_db(settings)
    if db is None:
        return []
    try:
        docs = await db[settings.MONGODB_TERMINOLOGY_COLLECTION_NAME].find(
            {}, {"terms": 1, "_id": 0}
        ).to_list(length=None)
        seen: set[str] = set()
        all_terms: list[str] = []
        for doc in docs:
            for t in doc.get("terms") or []:
                key = str(t).strip()
                if key and key not in seen:
                    seen.add(key)
                    all_terms.append(key)
        result = all_terms[:200]  # cap so the prompt stays manageable
        _terms_cache = (result, time.monotonic())
        return result
    except Exception as e:
        logger.warning("Could not load Arabic terminology: %s", e)
        return []
