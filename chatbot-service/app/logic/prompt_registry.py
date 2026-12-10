"""Per-key system-instruction overrides for the chat pipeline's prompts.

Admins write an override via PUT /prompts/{key}; the prompt builders call
get_system_override() synchronously from the in-memory cache.

Overrides are written through to dbo.prompt_overrides and loaded at startup
so they survive pod restarts. The in-memory dict is the read path — fast and
synchronous for the pipeline. set_override / clear_override are async because
they write to the DB before updating the cache.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.db.database_service import DatabaseService

logger = logging.getLogger(__name__)

PROMPT_KEYS = ("intent", "system_answer", "rewrite", "rerank")

_REAL_TEMPLATES: dict[str, str] = {
    "intent": (
        "Classify the latest user message as one of: chitchat (small talk, greetings, off-topic), "
        "kb_overview (asks what the knowledge base covers), or knowledge (a real question to answer "
        "from documents). Output ONLY a JSON object: {\"intent\": \"<label>\", \"reply\": \"<reply if chitchat/kb_overview, else empty>\"}."
    ),
    "system_answer": (
        "Use the numbered <context> passages to answer the user's question. Cite passages inline as [n]. "
        "Answer in the same language as the question. If the question is unrelated to the context, say so "
        "and name what the knowledge base covers. Never hallucinate facts not in the passages."
    ),
    "rewrite": (
        "Rewrite the latest user question, using the conversation history for context, into 1-3 standalone "
        "search queries optimised for dense vector and BM25 retrieval. Detect the language. "
        "Output JSON: {\"queries\": [...], \"language\": \"<English|...>\", \"standalone\": \"<single best query>\"}."
    ),
    "rerank": (
        "Given a user question and a list of retrieved passages, reorder the passages from most to least "
        "relevant. Output a JSON array of passage numbers in relevance order: [3, 1, 2, ...]."
    ),
}

_OVERRIDES: dict[str, str] = {}
_VERSIONS: dict[str, int] = {k: 1 for k in PROMPT_KEYS}


def get_template(key: str) -> str:
    """The base template text for `key`, or '' if unknown."""
    return _REAL_TEMPLATES.get(key, "")


def get_system_override(key: str) -> str | None:
    """The admin-set custom instruction for this prompt, or None if not set."""
    return _OVERRIDES.get(key) or None


async def load_overrides_from_db(db_service: "DatabaseService") -> None:
    """Seed the in-memory cache from dbo.prompt_overrides at startup."""
    try:
        from app.services.db.stored_procedures import StoredProcedures
        result = await db_service.call_procedure(StoredProcedures.LIST_PROMPT_OVERRIDES, [])
        rows = result[0] if result else []
        for row in rows:
            key = row.get("key")
            template = row.get("template")
            version = int(row.get("version") or 1)
            if key in PROMPT_KEYS and template:
                _OVERRIDES[key] = template
                _VERSIONS[key] = version
        if rows:
            logger.info("Loaded %d prompt override(s) from DB.", len(rows))
    except Exception:
        logger.warning("Could not load prompt overrides from DB; using built-in templates.", exc_info=True)


async def set_override(db_service: "DatabaseService", key: str, template: str) -> int:
    """Write an override to DB and update the in-memory cache. Returns new version."""
    from app.services.db.stored_procedures import StoredProcedures
    new_version = _VERSIONS.get(key, 1) + 1
    _OVERRIDES[key] = template
    _VERSIONS[key] = new_version
    try:
        await db_service.call_procedure(
            StoredProcedures.UPSERT_PROMPT_OVERRIDE, [key, template, new_version]
        )
    except Exception:
        logger.warning("Could not persist prompt override for '%s' to DB.", key, exc_info=True)
    return new_version


async def clear_override(db_service: "DatabaseService", key: str) -> int:
    """Remove an override from DB and from the in-memory cache. Returns version 1."""
    from app.services.db.stored_procedures import StoredProcedures
    _OVERRIDES.pop(key, None)
    _VERSIONS[key] = 1
    try:
        await db_service.call_procedure(
            StoredProcedures.DELETE_PROMPT_OVERRIDE, [key]
        )
    except Exception:
        logger.warning("Could not delete prompt override for '%s' from DB.", key, exc_info=True)
    return 1


def all_prompts() -> list[dict[str, Any]]:
    """All prompt entries as dicts, for the list endpoint."""
    return [
        {
            "key": k,
            "name": _pretty_name(k),
            "description": _descriptions[k],
            "template": _OVERRIDES.get(k) or _REAL_TEMPLATES[k],
            "version": _VERSIONS.get(k, 1),
            "has_override": k in _OVERRIDES,
        }
        for k in PROMPT_KEYS
    ]


def get_prompt(key: str) -> dict[str, Any] | None:
    if key not in PROMPT_KEYS:
        return None
    return {
        "key": key,
        "name": _pretty_name(key),
        "description": _descriptions[key],
        "template": _OVERRIDES.get(key) or _REAL_TEMPLATES[key],
        "version": _VERSIONS.get(key, 1),
        "has_override": key in _OVERRIDES,
    }


_pretty_name = {
    "intent": "Intent Classification",
    "system_answer": "Answer Generation",
    "rewrite": "Query Rewrite & Expansion",
    "rerank": "Passage Reranker",
}.__getitem__

_descriptions = {
    "intent": "Runs before the search. Decides whether the message is small talk, a 'what do you have?' question, or a real knowledge query.",
    "system_answer": "Builds the main answer prompt from retrieved passages. Controls citations, language, and off-topic refusals.",
    "rewrite": "Rewrites the latest question into 1-3 standalone search queries. Also detects the question's language.",
    "rerank": "After retrieval: asks the model to reorder the retrieved passages by relevance before they are shown to the answer step.",
}
