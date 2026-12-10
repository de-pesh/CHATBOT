"""Translate step: convert the answer to the question's language when needed.

The step is a no-op when the answer is already in the right script. When
translation is needed it loads the Arabic glossary (framework terminology),
calls the helper/main model, and validates that every citation marker survived
and that the text actually changed (unless the original was already in the
query's script, e.g. Urdu written in Arabic letters).

If the LLM returns an unusable translation the step retries once on the main
model with an explicit rule reminder. If that also fails the original response
is returned unchanged — a good-faith answer in the wrong script is still
better than nothing.

Entry points:
  needs_translation(language, query_text, response, settings) -> bool
  translate(chat_llm, settings, query_text, language, response) -> str
"""
from __future__ import annotations

import logging
from functools import partial

from app.chat._helpers import helper_json, script_args_of
from app.config import Settings
from app.logic.chat_turn import needs_translation as _needs_translation
from app.logic.language import answered_in_query_script, script_of
from app.logic.prompts import ENGLISH, TRANSLATE_RETRY_REMINDER, format_translate_prompt
from app.logic.replies import is_usable_translation, parse_json_response, with_reminder
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)


def needs_translation(language: str | None, query_text: str, response: str, settings: Settings) -> bool:
    """True when the answer should be translated into the query's language."""
    args = script_args_of(settings)
    return _needs_translation(language, query_text, response, **args)


async def translate(
    chat_llm: ChatLLM,
    settings: Settings,
    query_text: str,
    language: str | None,
    response: str,
    glossary: list | None = None,
) -> str:
    """Return `response` translated into the query's language, or `response` unchanged on failure.

    `glossary` may be passed in when it was already loaded earlier in the same turn (Arabic fallback
    path in pipeline.py) so the terminology store is not queried a second time.
    """
    s = settings
    script_args = script_args_of(s)

    is_arabic_query = script_of(query_text, script_args["query_min_letters"], script_args["script_share"]) == "arabic"

    if glossary is None and is_arabic_query:
        from app.services.terminology_store import load_all_terms
        glossary = await load_all_terms(s) or None

    messages = format_translate_prompt(
        query_text=query_text,
        answer_text=response,
        arabic_framework_terms=is_arabic_query,
        glossary=glossary,
    )

    # Require the text to change only when the original answer is NOT already in the query's script
    # (e.g. Urdu in Arabic letters legitimately comes back unchanged — that's correct, not a failure).
    must_change = language not in (None, ENGLISH) and not answered_in_query_script(
        query_text, response, **script_args,
    )
    usable = partial(
        is_usable_translation,
        original=response.strip(),
        must_change=must_change,
        min_ratio=s.TRANSLATION_MIN_RATIO,
    )

    try:
        data = await helper_json(chat_llm, messages, usable, "translate")
        if data is None:
            logger.warning("Translation was unusable; retrying with the rule spelled out.")
            retried = parse_json_response(
                await chat_llm.invoke_llm(with_reminder(messages, TRANSLATE_RETRY_REMINDER))
            )
            data = retried if retried is not None and usable(retried) else None
        if data and "final_answer" in data:
            return data["final_answer"]
        logger.warning("No usable translation; sending the answer as generated.")
    except Exception as e:
        logger.warning("Translation failed; using original response: %s", e)

    return response
