"""Search step: run hybrid vector search across the right MongoDB collections.

For Arabic queries, the Arabic collection is searched first. If it yields enough
hits (>= ARABIC_SEARCH_MIN_HITS), those are used directly so the answer can come
from Arabic documents with no translation. Otherwise the English and mixed
collections are also searched and the results are combined (Arabic fallback).

For non-Arabic queries, both the English collection and the mixed-language
collection are searched in parallel, then fused together by rank.

Returns (fused_hits, searched_collections, arabic_fallback_flag).
"""
from __future__ import annotations

import asyncio
import logging
import math

from fastapi import HTTPException, status

from app.chat._helpers import script_args_of
from app.config import Settings
from app.controllers.chat_context import fetch_context
from app.logic.chat_turn import split_search_results
from app.logic.language import script_of
from app.logic.rerank import fuse_query_hits
from app.logic.trace import hits_summary, top_score_of
from app.logic.versions import VersionScope
from app.services.vector.search_runtime import SearchRuntime

logger = logging.getLogger(__name__)


def _is_arabic(query_text: str, settings: Settings) -> bool:
    args = script_args_of(settings)
    return script_of(query_text, args["query_min_letters"], args["script_share"]) == "arabic"


async def _gather(
    search: SearchRuntime,
    questions: list[str],
    collection_name: str,
    limit: int,
    version_scope: VersionScope,
    neighbour_chunks: int = 0,
) -> tuple[list, list, int]:
    results = await asyncio.gather(
        *(
            fetch_context(
                search, collection_name=collection_name, search_query=q, limit=limit,
                version_scope=version_scope, neighbour_chunks=neighbour_chunks,
            )
            for q in questions
        ),
        return_exceptions=True,
    )
    return split_search_results(results)


async def search(
    search_runtime: SearchRuntime,
    settings: Settings,
    questions: list[str],
    query_text: str,
    version_scope: VersionScope,
    trace: dict,
) -> tuple[list, list[str], bool]:
    """Search the knowledge base for the given questions.

    Returns (fused_hits, searched_collections, arabic_fallback).
    """
    s = settings
    limit = s.SEARCH_RESULT_LIMIT
    # Arabic queries search with a wider per-query limit so more candidates reach
    # the reranker before the RERANK_MAX_CANDIDATES cap applies.
    ar_limit = math.ceil(limit * s.ARABIC_SEARCH_LIMIT_MULTIPLIER)

    nc = s.NEIGHBOUR_CHUNKS

    if _is_arabic(query_text, s):
        # --- Arabic primary path ---
        ar_hits, ar_failures, ar_empty = await _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME_AR, ar_limit, version_scope, nc)
        for f in ar_failures:
            logger.error("Arabic context fetch failed: %s", f, exc_info=f)
        if ar_empty:
            logger.info("Arabic context fetch: no results for %d query(ies).", ar_empty)

        if s.MIN_RELEVANCE_SCORE > 0:
            ar_hits = [[h for h in hits if float(h.get("score") or 0) >= s.MIN_RELEVANCE_SCORE] for hits in ar_hits]

        ar_fused = fuse_query_hits(ar_hits, s.QUERY_FUSION_RRF_K)
        if len(ar_fused) >= s.ARABIC_SEARCH_MIN_HITS:
            trace["top_score"] = top_score_of([h for hits in ar_hits for h in hits])
            trace["retrieved"] = hits_summary(ar_fused, s.TRACE_MAX_HITS)
            trace["ar_primary"] = True
            return ar_fused, [s.MONGODB_COLLECTION_NAME_AR], False

        # --- Arabic fallback: search English + mixed too ---
        logger.info("Arabic query: only %d hit(s) in Arabic; falling back to English/mixed.", len(ar_fused))
        combined = list(ar_hits)

        en_hits, en_failures, _ = await _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME, ar_limit, version_scope, nc)
        for f in en_failures:
            logger.error("English context fetch failed: %s", f, exc_info=f)
        if s.MIN_RELEVANCE_SCORE > 0:
            en_hits = [[h for h in hits if float(h.get("score") or 0) >= s.MIN_RELEVANCE_SCORE] for hits in en_hits]
        combined.extend(en_hits)

        mx_hits, mx_failures, _ = await _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME_MIXED, ar_limit, version_scope, nc)
        for f in mx_failures:
            logger.warning("Mixed context fetch failed: %s", f, exc_info=f)
        if s.MIN_RELEVANCE_SCORE > 0:
            mx_hits = [[h for h in hits if float(h.get("score") or 0) >= s.MIN_RELEVANCE_SCORE] for hits in mx_hits]
        combined.extend(mx_hits)

        all_failures = ar_failures + en_failures + mx_failures
        if all_failures and len(all_failures) == len(questions) * 3:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "The knowledge-base search is unavailable right now. Please try again in a moment.")

        fused = fuse_query_hits(combined, s.QUERY_FUSION_RRF_K)
        trace["top_score"] = top_score_of([h for hits in combined for h in hits])
        trace["ar_primary"] = False
        trace["retrieved"] = hits_summary(fused, s.TRACE_MAX_HITS)
        searched = [s.MONGODB_COLLECTION_NAME_AR, s.MONGODB_COLLECTION_NAME, s.MONGODB_COLLECTION_NAME_MIXED]
        return fused, searched, True

    # --- Non-Arabic path ---
    # Run EN, mixed, and (when cross-lingual is enabled) Arabic collections in parallel.
    # text-embedding-3-large is multilingual — English queries still surface relevant Arabic content.
    if s.CROSS_LINGUAL_SEARCH_ENABLED:
        (en_hits, en_failures, en_empty), (mx_hits, mx_failures, _), (ar_cl_hits, ar_cl_failures, _) = (
            await asyncio.gather(
                _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME, limit, version_scope, nc),
                _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME_MIXED, limit, version_scope, nc),
                _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME_AR, ar_limit, version_scope, nc),
            )
        )
        for f in ar_cl_failures:
            logger.warning("Arabic cross-lingual context fetch failed: %s", f, exc_info=f)
    else:
        en_hits, en_failures, en_empty = await _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME, limit, version_scope, nc)
        mx_hits, mx_failures, _ = await _gather(search_runtime, questions, s.MONGODB_COLLECTION_NAME_MIXED, limit, version_scope, nc)
        ar_cl_hits, ar_cl_failures = [], []
    for f in en_failures:
        logger.error("Context fetch failed: %s", f, exc_info=f)
    for f in mx_failures:
        logger.warning("Mixed context fetch failed: %s", f, exc_info=f)
    if en_empty:
        logger.warning("Context fetch: no results for %d query(ies).", en_empty)

    all_failures = en_failures + mx_failures
    if all_failures and len(all_failures) == len(questions) * 2:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "The knowledge-base search is unavailable right now. Please try again in a moment.")

    all_hits = en_hits + mx_hits + ar_cl_hits
    trace["top_score"] = top_score_of([h for hits in all_hits for h in hits])

    if s.MIN_RELEVANCE_SCORE > 0:
        kept = [[h for h in hits if float(h.get("score") or 0) >= s.MIN_RELEVANCE_SCORE] for hits in all_hits]
        dropped = sum(len(a) - len(b) for a, b in zip(all_hits, kept))
        if dropped:
            logger.info("Dropped %d hit(s) below MIN_RELEVANCE_SCORE=%s.", dropped, s.MIN_RELEVANCE_SCORE)
        all_hits = kept

    fused = fuse_query_hits(all_hits, s.QUERY_FUSION_RRF_K)
    trace["retrieved"] = hits_summary(fused, s.TRACE_MAX_HITS)
    searched = [s.MONGODB_COLLECTION_NAME, s.MONGODB_COLLECTION_NAME_MIXED]
    if s.CROSS_LINGUAL_SEARCH_ENABLED:
        searched.append(s.MONGODB_COLLECTION_NAME_AR)
    return fused, searched, False
