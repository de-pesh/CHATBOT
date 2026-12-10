"""Rewrite step: rephrase the user's question into better search queries.

Returns (questions, language, standalone):
  questions   — list of search queries (expanded if the question asks for a list)
  language    — detected language of the query ("arabic", "english", …) or None
  standalone  — a self-contained rephrasing of the question (without chat history)

For Arabic list queries, ordinal sub-queries are appended so each numbered section
of the answer has a matching search query aimed at it.
"""
from __future__ import annotations

import logging

from app.chat._helpers import helper_json, script_args_of
from app.config import Settings
from app.logic.chat_turn import (
    expand_for_list,
    is_list_query,
    usable_rewrite,
)
from app.logic.language import script_of
from app.logic.prompts import fetch_new_query_prompt, parse_new_queries
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)


def _is_arabic(query_text: str, script_args: dict) -> bool:
    return script_of(
        query_text,
        script_args["query_min_letters"],
        script_args["script_share"],
    ) == "arabic"


async def rewrite(
    chat_llm: ChatLLM,
    settings: Settings,
    history: list,
    query_text: str,
    catalog_text: str,
) -> tuple[list[str], str | None, str]:
    """Rephrase the question into one or more focused search queries.

    Returns (questions, language, standalone).
    """
    s = settings
    script_args = script_args_of(s)
    data = await helper_json(
        chat_llm,
        fetch_new_query_prompt(
            history, query_text, catalog_text,
            s.REWRITE_EXPANSION_BUDGET, s.REWRITE_HISTORY_TURNS, s.REWRITE_HISTORY_CHARS,
            last_turn_chars=s.REWRITE_LAST_TURN_CHARS,
        ),
        usable_rewrite, "rewrite",
    )
    logger.info("Rephrased questions: %s", data)
    questions, language, standalone = parse_new_queries(
        data, query_text, s.REWRITE_MAX_QUERIES, s.REWRITE_EXPANSION_BUDGET
    )
    if s.LIST_EXPANSION_ENABLED and is_list_query(query_text):
        is_ar = _is_arabic(query_text, script_args)
        questions = expand_for_list(questions, standalone, s.LIST_EXPANSION_MAX_EXTRAS, arabic=is_ar)
        logger.info("List query detected; expanded to %d sub-queries.", len(questions))
    return questions, language, standalone
