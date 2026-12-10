"""Answer step: build the final prompt and stream the LLM's response.

Two functions:

  answer_messages — builds the full message list (history + system + passages +
                    question) ready to send to the LLM.

  stream_answer   — calls the LLM and yields tokens as they arrive. Records the
                    time-to-first-token in the TurnTimer.

  in_query_script — regenerates the answer once if it came out in the wrong script.
                    The retry adds a plain-language reminder of the expected language.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from app.chat._helpers import TurnTimer, script_args_of
from app.config import Settings
from app.logic.language import wrong_script
from app.logic.prompts import fetch_final_prompt, language_reminder
from app.logic.replies import with_reminder
from app.logic.versions import VersionScope
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)


def answer_messages(
    history: list,
    settings: Settings,
    passages: list,
    query_text: str,
    catalog_names: str,
    language: str | None,
    standalone: str,
    user_context: dict | None,
    version_scope: VersionScope,
    glossary: list | None = None,
) -> list:
    """Full message list (history + final prompt) ready for the LLM."""
    return history + fetch_final_prompt(
        passages,
        question=query_text,
        catalog_names=catalog_names,
        standalone_question=standalone,
        language=(language or "").title(),
        user_context=user_context,
        version_scope=version_scope,
        glossary=glossary,
    )


async def stream_answer(
    chat_llm: ChatLLM,
    messages: list,
    timer: TurnTimer,
) -> AsyncIterator[str]:
    """Yield the answer's tokens as they arrive. Records first-token latency in `timer`."""
    first = True
    async for token in chat_llm.stream_llm(messages):
        if first:
            timer.since_stage("first_token_ms")
            first = False
        yield token


async def in_query_script(
    chat_llm: ChatLLM,
    settings: Settings,
    messages: list,
    language: str | None,
    query_text: str,
    response: str,
) -> str:
    """Return `response`, or a corrected version if it came out in the wrong script.

    The LLM is retried once with an explicit language reminder. If the retry also
    comes back in the wrong script, the original response is returned unchanged —
    the caller should not silently swallow a good-faith answer.
    """
    script_args = script_args_of(settings)
    if not wrong_script(query_text, response, **script_args):
        return response
    logger.warning("lang=script_mismatch — model answered in wrong script; regenerating once (language=%s).", language)
    retried = await chat_llm.invoke_llm(with_reminder(messages, language_reminder(language)))
    if retried and not wrong_script(query_text, retried, **script_args):
        logger.info("lang=script_fixed — regenerated answer is now in the correct script.")
        return retried
    logger.warning("lang=script_still_wrong — regenerated answer still in wrong script; using original.")
    return response
