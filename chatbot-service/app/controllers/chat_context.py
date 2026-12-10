import logging
import time

from app.logic.fusion import result_fields
from app.services.vector.search_runtime import SearchRuntime

logger = logging.getLogger(__name__)


async def fetch_context(
        runtime: SearchRuntime,
        collection_name: str,
        search_query: str,
        limit: int,
        version_scope=None,
        neighbour_chunks: int = 0,
) -> list[dict]:
    """Runs the hybrid search in-process (see SearchRuntime) and returns each hit as
    a plain dict - {"id", "score", "metadata"} - so callers (deduplication, reranking,
    prompt construction) work with ordinary Python data regardless of what the vector
    store's own hit shape is. "metadata" already carries "textContent".

    When neighbour_chunks > 0, up to that many successor chunks (by chunk_index, same
    document) are fetched for each hit and appended. This recovers content that spans
    multiple chunks but whose later chunks ranked too low to be retrieved directly.

    Raises rather than returning nothing on failure: a total vector-store outage
    cannot look identical to "this query legitimately matched nothing"; the chat
    turn's asyncio.gather(..., return_exceptions=True) handles it per query.
    """
    runtime.last_search_at = time.monotonic()
    hits = await runtime.search(search_query, collection_name, limit, version_scope=version_scope)
    results = []
    seen_ids: set[str] = set()
    for hit in hits:
        doc_id, score, metadata = result_fields(hit)
        seen_ids.add(doc_id)
        results.append({"id": doc_id, "score": score, "metadata": metadata})

    if neighbour_chunks > 0 and hits:
        try:
            # Build a per-source-file max score so neighbours inherit a meaningful
            # score and are not dropped by MIN_RELEVANCE_SCORE filters downstream.
            score_by_sfid: dict[str, float] = {}
            for hit in hits:
                sfid = (hit.get("metadata") or {}).get("source_file_id")
                if sfid:
                    score_by_sfid[sfid] = max(score_by_sfid.get(sfid, 0.0), hit.get("score", 0.0))

            store = await runtime.store()
            neighbours = await store.fetch_neighbours(hits, neighbour_chunks, collection_name, window_before=1)
            for n in neighbours:
                doc_id, _, metadata = result_fields(n)
                if doc_id not in seen_ids:
                    seen_ids.add(doc_id)
                    inherited = score_by_sfid.get(metadata.get("source_file_id"), 0.0)
                    results.append({"id": doc_id, "score": inherited, "metadata": metadata})
        except Exception as e:
            logger.warning("Neighbour expansion failed (%s); proceeding without neighbours.", e)

    return results
