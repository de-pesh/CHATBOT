"""Chat pipeline: one full turn, from raw query to streamed answer.

Orchestrates every step in order:
  intent (concurrent with rewrite) → rewrite → search → rerank → answer → translate

Yields progress events the HTTP layer can stream to the browser. The step files
(intent.py, rewrite.py, etc.) hold the per-step logic; this file is only the
sequence, the gates between steps, and the shared state threaded through them.

Two public functions:
  process_chat_stream — async generator, yields events as the work happens.
  process_chat        — drives process_chat_stream and returns the final ChatResult.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable

from app.chat._helpers import TurnTimer
from app.chat.answer import answer_messages, in_query_script, stream_answer
from app.chat.intent import (
    ask_intent,
    greeting_reply,
    is_simple_greeting,
    wants_intent_check,
)
from app.chat.rerank import rerank
from app.chat.rewrite import rewrite
from app.chat.search import search
from app.chat.translate import needs_translation, translate
from app.config import Settings
from app.logic.chat_events import (
    STAGE_FINALISING,
    STAGE_GENERATING,
    STAGE_REPHRASING,
    STAGE_RERANKING,
    STAGE_RETRIEVING,
    delta_event,
    diversion_events,
    no_evidence_events,
    result_event,
    sources_event,
    stage_event,
)
from app.logic.prompts import INTENT_CHITCHAT
from app.logic.chat_turn import (
    history_for_model,
    query_text_of,
)
from app.logic.grounding import cited_passage_texts
from app.logic.language import script_of
from app.logic.prompts import build_sources, simple_greeting_reply
from app.logic.versions import LATEST, detect_scope
from app.models.chat import ChatResult
from app.services.llm.chat_llm import ChatLLM
from app.services.vector.search_runtime import SearchRuntime

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_arabic(query_text: str, settings: Settings) -> bool:
    return script_of(
        query_text,
        settings.LANGUAGE_QUERY_MIN_LETTERS,
        settings.LANGUAGE_SCRIPT_SHARE,
    ) == "arabic"


def _day_starts(settings: Settings) -> tuple[int, int, int, int]:
    return (
        settings.GREETING_MORNING_START_HOUR,
        settings.GREETING_AFTERNOON_START_HOUR,
        settings.GREETING_EVENING_START_HOUR,
        settings.GREETING_NIGHT_START_HOUR,
    )


async def _load_catalog(catalog_task: asyncio.Task | None) -> tuple[str, str]:
    """(catalog_text, document_names); ("", "") on failure or when no catalog."""
    if catalog_task is None:
        return "", ""
    try:
        return await catalog_task
    except Exception:
        logger.warning("Could not load the KB catalog for this turn.", exc_info=True)
        return "", ""


def _verdict(task: asyncio.Task | None) -> tuple | None:
    return task.result() if task is not None and task.done() else None


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

async def process_chat_stream(
    settings: Settings,
    chat_history: list,
    query,
    chat_llm: ChatLLM,
    search_runtime: SearchRuntime,
    catalog: Awaitable[tuple] | None = None,
    local_hour: int | None = None,
    user_context: dict | None = None,
) -> AsyncIterator[dict]:
    """Run one chat turn, yielding progress events as the work happens.

    Event shapes (built in app/logic/chat_events.py):
      {"type": "stage",   "stage": "rephrasing"|"retrieving"|"reranking"|"generating"|"finalising"}
      {"type": "delta",   "text": "..."}
      {"type": "sources", "sources": [...]}
      {"type": "result",  "result": ChatResult}  — always last
    """
    s = settings
    timer = TurnTimer()
    trace: dict = {}

    history = history_for_model(chat_history)
    query_text = query_text_of(query).strip("'\"‘’“”")
    overview = s.KB_OVERVIEW_ENABLED

    logger.info("━━━ CHAT ▶ query=%r", query_text)

    version_scope = detect_scope(query_text) if s.VERSION_DETECTION_ENABLED else LATEST
    trace["version_scope"] = str(version_scope.mode) + (
        f":{version_scope.token}" if version_scope.token else ""
    )

    catalog_task = asyncio.ensure_future(catalog) if catalog is not None else None
    offers_intent = wants_intent_check(s.INTENT_ROUTING_ENABLED, query_text, s.INTENT_MAX_WORDS)

    # --- bare greeting shortcut (no model call) ---
    if offers_intent and is_simple_greeting(query_text):
        reply = simple_greeting_reply(local_hour, _day_starts(s), user_context, query_text=query_text)
        timer.since_turn("pipeline_ms")
        logger.info("━━━ CHAT ✓ diverted=greeting (%dms)", timer.timings.get("pipeline_ms", 0))
        for event in diversion_events(INTENT_CHITCHAT, reply, timer.timings, trace):
            yield event
        return

    yield stage_event(STAGE_REPHRASING)

    # Rewrite and intent check race each other; a greeting answer cancels the search.
    catalog_text_for_rewrite = ""
    if overview and catalog_task is not None:
        catalog_text_for_rewrite = (await _load_catalog(catalog_task))[0]

    rewrite_task = asyncio.create_task(
        rewrite(chat_llm, s, history, query_text, catalog_text_for_rewrite)
    )
    intent_task = None
    if offers_intent:
        catalog_text_intent, names = await _load_catalog(catalog_task)
        intent_task = asyncio.create_task(
            ask_intent(chat_llm, s, history, query_text, catalog_text_intent, names, local_hour, user_context)
        )

    search_task = None
    try:
        if intent_task is not None:
            await asyncio.wait({intent_task, rewrite_task}, return_when=asyncio.FIRST_COMPLETED)
            if diverted := _verdict(intent_task):
                timer.since_turn("pipeline_ms")
                logger.info("━━━ CHAT ✓ diverted=%s (pre-search, %dms)", diverted[0], timer.timings.get("pipeline_ms", 0))
                for event in diversion_events(diverted[0], diverted[1], timer.timings, trace):
                    yield event
                return

        questions, language, standalone = await rewrite_task
        timer.lap("rephrase_ms")
        logger.info("━━━ CHAT [1/4] REWRITE → %d quer%s, lang=%s (%dms)",
                    len(questions), "y" if len(questions) == 1 else "ies",
                    language or "?", timer.timings.get("rephrase_ms", 0))

        trace["queries"] = [q[:s.TRACE_QUERY_MAX_CHARS] for q in questions]
        trace["language"] = language

        if language is None and _is_arabic(query_text, s):
            language = "arabic"

        yield stage_event(STAGE_RETRIEVING)
        search_task = asyncio.create_task(
            search(search_runtime, s, questions, query_text, version_scope, trace)
        )
        if intent_task is not None:
            await asyncio.wait({search_task, intent_task}, return_when=asyncio.FIRST_COMPLETED)
            if diverted := _verdict(intent_task):
                timer.since_turn("pipeline_ms")
                for event in diversion_events(diverted[0], diverted[1], timer.timings, trace):
                    yield event
                return

        hits, searched_collections, arabic_fallback = await search_task
        timer.lap("retrieve_ms")
        logger.info("━━━ CHAT [2/4] SEARCH → %d hit(s) from %s%s (%dms)",
                    len(hits), ", ".join(searched_collections),
                    " [ar-fallback]" if arabic_fallback else "",
                    timer.timings.get("retrieve_ms", 0))

        if diverted := _verdict(intent_task):
            timer.since_turn("pipeline_ms")
            for event in diversion_events(diverted[0], diverted[1], timer.timings, trace):
                yield event
            return

        yield stage_event(STAGE_RERANKING)
        passages = await rerank(chat_llm, s, hits, query_text, version_scope, trace)
        timer.lap("rerank_ms")
        logger.info("━━━ CHAT [3/4] RERANK → %d passage(s) (%dms)",
                    len(passages), timer.timings.get("rerank_ms", 0))

        if intent_task is not None:
            with timer.gate("intent_wait_ms"):
                diverted = await intent_task
            if diverted:
                timer.since_turn("pipeline_ms")
                for event in diversion_events(diverted[0], diverted[1], timer.timings, trace):
                    yield event
                return

        if not passages and s.NO_EVIDENCE_GATE_ENABLED:
            no_ev_reply = s.NO_EVIDENCE_REPLY
            if needs_translation(language, query_text, no_ev_reply, s):
                no_ev_reply = await translate(chat_llm, s, query_text, language, no_ev_reply)
            logger.info("No usable passages; answering with the no-evidence reply.")
            timer.since_turn("pipeline_ms")
            logger.info("━━━ CHAT ✓ no-evidence gate (%dms total)", timer.timings.get("pipeline_ms", 0))
            for event in no_evidence_events(no_ev_reply, searched_collections, timer.timings, trace):
                yield event
            return

        catalog_names = ""
        if overview:
            _, catalog_names = await _load_catalog(catalog_task)

    finally:
        for task in (rewrite_task, intent_task, search_task):
            if task is not None and not task.done():
                task.cancel()

    sources = build_sources(passages, show_versions=version_scope.wants_older_versions)
    yield sources_event(sources)
    yield stage_event(STAGE_GENERATING)

    # Glossary is only needed on the fallback path: context is English/mixed so the model
    # has no Arabic source text to copy terms from and needs the reference to use the
    # correct regulatory Arabic. On the primary path the Arabic passages supply the terms.
    glossary: list | None = None
    if arabic_fallback:
        from app.services.terminology_store import load_all_terms
        try:
            glossary = await load_all_terms(s) or None
        except Exception:
            logger.warning("Could not load Arabic glossary for answer step; proceeding without it.")

    msgs = answer_messages(history, s, passages, query_text, catalog_names, language, standalone, user_context, version_scope, glossary=glossary)
    tokens: list[str] = []
    async for token in stream_answer(chat_llm, msgs, timer):
        tokens.append(token)
        yield delta_event(token)

    response = await in_query_script(chat_llm, s, msgs, language, query_text, "".join(tokens))
    timer.lap("generate_ms")

    cited_passages = cited_passage_texts(passages)

    # Translate only when actually needed (answer came out in the wrong language).
    # Arabic fallback no longer forces a second LLM pass: the glossary is now injected
    # at the answer step, so the main model already used the correct terms.
    if needs_translation(language, query_text, response, s):
        logger.info("lang=translate_needed — model did not answer in %r; running translate step.", language)
        yield stage_event(STAGE_FINALISING)
        response = await translate(chat_llm, s, query_text, language, response, glossary=glossary)
        timer.lap("translate_ms")
    elif language and language.lower() != "english":
        logger.info("lang=model_self — model answered in %r without translation (language=%s, ar_fallback=%s).",
                    language, language, arabic_fallback)

    timer.since_turn("pipeline_ms")
    logger.info("━━━ CHAT [4/4] ANSWER → %d token(s), total=%dms  rewrite=%d search=%d rerank=%d gen=%d",
                len(tokens), timer.timings.get("pipeline_ms", 0),
                timer.timings.get("rephrase_ms", 0), timer.timings.get("retrieve_ms", 0),
                timer.timings.get("rerank_ms", 0), timer.timings.get("generate_ms", 0))
    yield result_event(response, searched_collections, sources, timer.timings, passages=cited_passages, trace=trace, version_scope=version_scope)


async def process_chat(
    settings: Settings,
    chat_history: list,
    query,
    chat_llm: ChatLLM,
    search_runtime: SearchRuntime,
    catalog: Awaitable[tuple] | None = None,
    local_hour: int | None = None,
    user_context: dict | None = None,
) -> ChatResult:
    """Run a chat turn to completion and return the final result.

    Drives process_chat_stream and discards progress events so callers that
    cannot stream get the same answer as those that can.
    """
    from contextlib import aclosing
    async with aclosing(process_chat_stream(
        settings=settings, chat_history=chat_history, query=query,
        chat_llm=chat_llm, search_runtime=search_runtime, catalog=catalog,
        local_hour=local_hour, user_context=user_context,
    )) as events:
        async for event in events:
            if event.get("type") == "result":
                return event["result"]
    raise RuntimeError("Chat pipeline produced no result.")
