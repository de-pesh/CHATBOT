"""Intent step: decide whether the message is small talk or a KB-overview request.

If yes, return a canned reply immediately so the full search pipeline never runs.
If no (or if the LLM call fails), return None — the pipeline carries on.

Two entry points:
- is_simple_greeting(query_text): instant, no model call, handles "hi"/"hey"/"hello".
- ask_intent(...): LLM classification for anything longer than a bare greeting.
"""
from __future__ import annotations

import logging

from app.chat._helpers import day_starts_of, helper_json, script_args_of
from app.config import Settings
from app.logic.catalog import names_a_document
from app.logic.chat_turn import intent_verdict, is_simple_greeting, wants_intent_check
from app.logic.language import wrong_script
from app.logic.prompts import (
    INTENT_LANGUAGE_REMINDER,
    fetch_intent_prompt,
    simple_greeting_reply,
)
from app.logic.replies import parse_json_response, with_reminder
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)

# Re-export so callers can import from one place.
__all__ = ["is_simple_greeting", "wants_intent_check", "greeting_reply", "ask_intent"]


def greeting_reply(settings: Settings, local_hour: int | None, user_context: dict | None = None) -> str:
    """The reply for a bare greeting — no model call."""
    return simple_greeting_reply(local_hour, day_starts_of(settings), user_context)


async def ask_intent(
    chat_llm: ChatLLM,
    settings: Settings,
    history: list,
    query_text: str,
    catalog_text: str,
    names: str,
    local_hour: int | None,
    user_context: dict | None = None,
) -> tuple[str, str] | None:
    """Return (intent, reply) when this message needs no KB search, else None.

    Covers greetings the model recognises as such ("hi, good morning!"), small
    talk, and KB-overview questions ("what topics do you cover?"). A failed or
    ambiguous result always returns None so the full pipeline runs — doubt is
    resolved in the user's favour.

    The reply is re-generated once if it comes back in the wrong script.
    """
    overview = settings.KB_OVERVIEW_ENABLED
    messages = fetch_intent_prompt(
        history, query_text, catalog_text, overview, local_hour,
        settings.INTENT_HISTORY_TURNS, settings.INTENT_HISTORY_CHARS,
        day_starts_of(settings), user_context,
    )
    script_args = script_args_of(settings)
    verdict = None
    for attempt in (messages, with_reminder(messages, INTENT_LANGUAGE_REMINDER)):
        try:
            raw = await chat_llm.invoke_helper(attempt, "intent")
        except Exception as e:
            logger.warning("Intent step failed (%s); running the full pipeline.", e)
            return None
        verdict = intent_verdict(
            parse_json_response(raw), overview, names,
            settings.KB_NAME_MENTION_MIN_CHARS, settings.NO_OVERVIEW_REPLY,
        )
        if verdict is None or not wrong_script(query_text, verdict[1], **script_args):
            break
        logger.warning("Intent reply came out in the wrong language; asking again.")
    else:
        logger.warning("Intent reply was in the wrong language twice; running the full pipeline.")
        return None
    if verdict and verdict[1] == settings.NO_OVERVIEW_REPLY:
        logger.warning("Intent reply named a document with the overview off; replaced it.")
    return verdict
