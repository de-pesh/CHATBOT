"""Step 3 of a chat turn: the prompt that orders the retrieved passages."""

import json


def fetch_rerank_prompt(
    query_text: str, candidates: list, top_k: int, id_chars: int, passage_chars: int,
    short_ids: bool = False, compare_versions: bool = False, list_coverage: bool = False,
):
    """
    Constructs a prompt asking the model to reorder retrieved passages by
    relevance to the original query, dropping any that don't belong.

    Hybrid search (vector + lexical, RRF-fused) optimises for recall, and
    query expansion (see fetch_new_query_prompt) widens the candidate pool
    further on purpose - several search queries, each returning its own hits,
    merged and deduplicated before this is ever called. That trade needs a
    precision pass afterwards or the extra recall just becomes extra noise in
    the final prompt; this is that pass.

    - query_text is the original user query, not a rephrased/expanded variant.
    - short_ids asks for only the first id_chars characters of each id in the
      reply. An id is a 36-character UUID, and writing up to top_k of those out
      is most of what the model spends its time on. What it reads is unchanged;
      only its reply is shorter. rerank.reorder_by_ids maps either kind of reply
      back, so the caller need not know which was asked.
    - id_chars and passage_chars are Settings.RERANK_ID_CHARS / RERANK_PASSAGE_CHARS:
      the reply's id length and how much of each candidate's text the model is shown.
    - compare_versions: the question asks to compare document versions. Passage headers
      include the version label so the model can tell them apart and keep coverage
      from each version.
    """
    reply_line = (
        f" Write each id as only its first {id_chars} characters." if short_ids else ""
    )
    example = (
        f'"{"1a2b3c4d5e6f"[:id_chars]}", "{"7a8b9c0d1e2f"[:id_chars]}"' if short_ids
        else '"id1", "id2"'
    )

    def _passage_header(c: dict) -> str:
        parts = [f"id: {json.dumps(str(c.get('id') or ''), ensure_ascii=False)}"]
        if compare_versions:
            from app.logic.versions import version_tag
            tag = version_tag(c.get("metadata") or {})
            if tag:
                parts.append(f"version: {tag}")
        return " | ".join(parts)

    def _passage_text(c: dict) -> str:
        """Enriched view of a chunk shown to the reranker.

        Prepends section_heading and Arabic article/clause refs so the reranker
        can score relevance even when the specific article text falls after the
        passage_chars cutoff in a long page-level chunk.
        """
        meta = c.get("metadata") or {}
        text = meta.get("textContent", "")
        heading = meta.get("section_heading") or ""
        arabic_refs = meta.get("arabic_refs") or []
        prefix_parts = []
        if heading and not text.startswith(heading):
            prefix_parts.append(heading)
        if arabic_refs:
            prefix_parts.append(" ".join(arabic_refs))
        prefix = "\n".join(prefix_parts)
        if prefix:
            # Reserve room for the prefix; then show as much body text as fits.
            body_chars = max(passage_chars - len(prefix) - 1, 0)
            return prefix + "\n" + text[:body_chars]
        return text[:passage_chars]

    # Each field JSON-encoded: passage text is document text, and one quote or
    # newline in it would otherwise run two passages together, or split one into
    # a line that reads like a further passage with an id of its own.
    passages = "\n".join(
        "- {} | content: {}".format(
            _passage_header(c),
            json.dumps(_passage_text(c), ensure_ascii=False),
        )
        for c in candidates
    )

    compare_line = ""
    if compare_versions:
        compare_line = (
            "\n    This is a comparison question. Keep at least 2 relevant passages from "
            "each version that appears above — both sides must be represented in your ranked list."
        )

    coverage_line = ""
    if list_coverage:
        coverage_line = (
            "\n    This question asks for a complete list or count (stages, steps, phases, types, "
            "members, items, occurrences, etc.). Ensure your ranked list covers ALL instances — "
            "include every passage that mentions a relevant item or contributes to the total, "
            "even if it appears less prominent individually. "
            "Missing any item is worse than including a less-central passage."
        )

    rerank_prompt = f"""You are ranking retrieved passages by how relevant they are to a user's question.

    Passages:
    {passages}

    Question: {query_text}

    Return ALL passage ids ordered from most to least relevant, up to {top_k}.
    Omit a passage only when it is entirely off-topic — if there is any chance it
    supports the answer, keep it. Missing a relevant passage is worse than
    including a borderline one.{reply_line}{compare_line}{coverage_line}

    Output strictly in JSON like:
    ```json
    {{"ranked_ids": [{example}]}}
    ```"""
    return [{"role": "user", "content": rerank_prompt}]
