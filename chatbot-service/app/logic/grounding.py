"""Passage-text helpers used by the chat pipeline."""


def cited_passage_texts(results: list) -> dict[int, str]:
    """{n: passage text}, numbered the same way app.logic.prompts.build_sources numbers a
    citation's file_name/page - so a "[2]" in the answer maps to passage_texts[2] here too."""
    return {n: (hit.get("metadata") or {}).get("textContent", "") for n, hit in enumerate(results, start=1)}
