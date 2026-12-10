"""Rerank step: deduplicate hits and reorder them by relevance with an LLM call.

The same chunk can appear in multiple fused hit lists (from different queries),
so deduplication runs first. Then the LLM picks the most relevant passages and
returns them in order. If the LLM call fails, the step falls back to the top-K
passages in score order — a degraded ranking is still better than no answer.

For comparison (ALL-mode) queries the shortlist is balanced so both document
versions get enough slots, and a post-rerank balancer fills any under-represented
version from unused candidates.

Returns the reranked list of passage dicts.
"""
from __future__ import annotations

import logging

from app.chat._helpers import helper_json
from app.config import Settings
from app.logic.chat_turn import is_aggregation_query, is_list_query, usable_rerank
from app.logic.prompts import fetch_rerank_prompt
from app.logic.rerank import balance_versions, dedupe_candidates, reorder_by_ids, rerank_shortlist_balanced, rerank_shortlist_pinned
from app.logic.trace import hits_summary
from app.logic.versions import Mode, VersionScope
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)


async def rerank(
    chat_llm: ChatLLM,
    settings: Settings,
    hits: list,
    query_text: str,
    version_scope: VersionScope,
    trace: dict,
) -> list:
    """Deduplicate and rerank `hits` by relevance to `query_text`.

    Returns the reranked list (at most RERANK_TOP_K entries).
    Falls back to score order if the LLM call or JSON parsing fails.
    """
    s = settings
    deduped = dedupe_candidates(hits)
    comparing = version_scope.mode is Mode.ALL

    if comparing:
        candidates = rerank_shortlist_balanced(deduped, s.RERANK_MAX_CANDIDATES, s.RERANK_COMPARE_MIN_PER_VERSION)
    else:
        candidates = rerank_shortlist_pinned(deduped, s.RERANK_MAX_CANDIDATES, s.RERANK_SUMMARY_PINS)

    if not candidates:
        return candidates

    fallback = candidates[:s.RERANK_TOP_K]
    try:
        data = await helper_json(
            chat_llm,
            fetch_rerank_prompt(
                query_text, candidates, s.RERANK_TOP_K, s.RERANK_ID_CHARS, s.RERANK_PASSAGE_CHARS,
                short_ids=s.RERANK_SHORT_IDS, compare_versions=comparing,
                list_coverage=is_list_query(query_text) or is_aggregation_query(query_text),
            ),
            usable_rerank, "rerank",
        )
        ranked_ids = data.get("ranked_ids") if data else None
        if ranked_ids:
            result = reorder_by_ids(candidates, ranked_ids, s.RERANK_ID_CHARS, s.RERANK_TOP_K) or fallback
        else:
            logger.warning("Reranker returned no usable ids; falling back to score order.")
            result = fallback
    except Exception as e:
        logger.warning("Reranking failed; falling back to score order: %s", e)
        result = fallback

    if comparing:
        result = balance_versions(result, deduped, s.RERANK_TOP_K, s.RERANK_COMPARE_MIN_PER_VERSION)

    trace["reranked"] = hits_summary(result, s.TRACE_MAX_HITS)
    logger.debug("[RERANK] %d chunk(s) after rerank: %s", len(result), trace["reranked"])
    return result
