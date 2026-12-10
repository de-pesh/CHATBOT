"""Generate synthetic aggregate (inventory) chunks from a document's extracted chunks.

These chunks consolidate items that are spread across many individual pages so that
a retrieval query such as "how many requirements are in this document?" or "كم متطلباً"
can be answered from a single retrieved passage, rather than requiring the reranker to
keep every individual page.

No LLM call is made: the inventory is built deterministically from metadata
(arabic_refs, section_heading) already produced by the chunker.

The synthetic chunks follow the same {"text", "metadata"} shape as chunker output
and are appended before the embed step, so they are indexed together with the
originals and share the same source_file_id (deleted when the document is deleted).
"""
from __future__ import annotations

import re
from typing import Any

_PAGE_HEADING_RE = re.compile(r"^# Page \d+$")
_HASH_PREFIX_RE  = re.compile(r"^#+\s*")
_LIST_ITEM_RE    = re.compile(
    r"^(\d+[.)،\-\s]|[•●○▪\-]\s|[٠-٩]+[.)،\s])"
)


def _heading_level(heading: str) -> int:
    m = re.match(r"^(#+) ", heading or "")
    return len(m.group(1)) if m else 0


def _strip_hashes(heading: str) -> str:
    return _HASH_PREFIX_RE.sub("", heading or "").strip()


def _first_line(text: str) -> str:
    return (text or "").split("\n")[0].strip()[:100]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_aggregate_chunks(
    chunks: list[dict[str, Any]],
    file_name: str = "",
    min_items: int = 3,
) -> list[dict[str, Any]]:
    """Return zero or more synthetic inventory chunks to append before embedding.

    Two families:

    **Document arabic-refs inventory** — when the full document contains
    ≥ min_items distinct Arabic article/clause references (المادة, البند,
    المعيار …) across its chunks, one bilingual inventory chunk is emitted
    that names them all with a total count.  This directly answers queries
    like "how many articles?" / "كم مادة يحتوي الإطار؟"

    **Section-item inventory** — for each semantic H1 heading (not a bare
    "# Page N" page delimiter) whose immediate sub-chunks carry ≥ min_items
    distinct H2+ headings or list-item first lines, one bilingual inventory
    chunk is emitted that lists those items with a total count.  This handles
    lists such as "المتطلب 1 … المتطلب 8" spread across eight consecutive pages.

    Both chunk families carry ``chunk_type="aggregate_summary"`` in their
    metadata so they can be identified later (e.g. for debugging or display),
    but that field has no effect on retrieval or citation generation.
    """
    synthetic: list[dict[str, Any]] = []

    # 1 — Document-level Arabic-ref inventory
    all_refs = _collect_arabic_refs(chunks)
    if len(all_refs) >= min_items:
        synthetic.append(_doc_ref_chunk(all_refs, file_name))

    # 2 — Section-level sub-item inventory
    for h1, items in _collect_section_items(chunks).items():
        if len(items) >= min_items:
            synthetic.append(_section_item_chunk(h1, items))

    return synthetic


# ---------------------------------------------------------------------------
# Data collection helpers
# ---------------------------------------------------------------------------

def _collect_arabic_refs(chunks: list[dict]) -> list[str]:
    """Deduplicated Arabic article/clause references across all chunks, order-preserving."""
    seen: set[str] = set()
    result: list[str] = []
    for c in chunks:
        for ref in (c.get("metadata") or {}).get("arabic_refs") or []:
            key = ref.strip()
            if key and key not in seen:
                seen.add(key)
                result.append(key)
    return result


def _collect_section_items(chunks: list[dict]) -> dict[str, list[str]]:
    """Map H1 heading → list of distinct H2+ sub-headings (or first-line proxies).

    Page-delimiter headings ("# Page N") are ignored as H1 anchors because they
    are structural, not semantic — grouping under them produces one huge section
    for every PDF page rather than one section per real topic.
    """
    sections: dict[str, list[str]] = {}
    seen_items: dict[str, set[str]] = {}
    current_h1 = "__doc__"

    for c in chunks:
        meta    = c.get("metadata") or {}
        heading = meta.get("section_heading") or ""
        level   = _heading_level(heading)

        if level == 1:
            if not _PAGE_HEADING_RE.match(heading):
                current_h1 = heading
        elif level >= 2:
            _add_item(sections, seen_items, current_h1, heading)
        else:
            # Headingless chunk: use its first line as a proxy item when it looks
            # like a numbered/bulleted list entry.
            first = _first_line(c.get("text") or "")
            if first and _LIST_ITEM_RE.match(first):
                _add_item(sections, seen_items, current_h1, first[:60])

    return sections


def _add_item(
    sections: dict[str, list[str]],
    seen:     dict[str, set[str]],
    h1:       str,
    item:     str,
) -> None:
    if h1 not in sections:
        sections[h1] = []
        seen[h1]     = set()
    key = item.strip()
    if key and key not in seen[h1]:
        seen[h1].add(key)
        sections[h1].append(item)


# ---------------------------------------------------------------------------
# Chunk-construction helpers
# ---------------------------------------------------------------------------

def _doc_ref_chunk(refs: list[str], file_name: str) -> dict[str, Any]:
    total = len(refs)
    label = f" ({file_name})" if file_name else ""
    en_items = ", ".join(refs)
    ar_items = "، ".join(refs)
    text = (
        f"Document inventory{label} — total articles/clauses: {total}\n"
        f"This document contains the following {total} article/clause reference(s): "
        f"{en_items}\n\n"
        f"ملخص المستند{label} — إجمالي المواد والبنود: {total}\n"
        f"يحتوي هذا المستند على {total} مرجعاً: {ar_items}"
    )
    return {
        "text": text,
        "metadata": {
            "section_heading": "",
            "chunk_type": "aggregate_summary",
            "aggregate_kind": "document_refs",
            "aggregate_count": total,
        },
    }


def _section_item_chunk(h1: str, items: list[str]) -> dict[str, Any]:
    total  = len(items)
    h1_str = _strip_hashes(h1) if h1 != "__doc__" else ""

    items_lines = "\n".join(f"- {_strip_hashes(it)}" for it in items)

    if h1_str:
        text = (
            f"Section inventory: {h1_str} — contains {total} item(s):\n"
            f"{items_lines}\n\n"
            f"ملخص القسم: {h1_str} — يحتوي على {total} عنصر:\n"
            f"{items_lines}"
        )
    else:
        text = (
            f"Document section inventory — {total} section(s):\n"
            f"{items_lines}\n\n"
            f"ملخص أقسام المستند — {total} قسم:\n"
            f"{items_lines}"
        )
    return {
        "text": text,
        "metadata": {
            "section_heading": h1 if h1 != "__doc__" else "",
            "chunk_type": "aggregate_summary",
            "aggregate_kind": "section_items",
            "aggregate_count": total,
        },
    }
