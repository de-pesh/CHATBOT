"""LLM-based section summary chunk generator.

After a document is indexed, generates one summary chunk per section heading.
Each summary is embedded and stored in the same vector-store collection as the
document's regular chunks (same `source_file_id`), so it is auto-deleted when
the document is deleted.

Retrieval behaviour: a section summary is semantically close to the chunks it
covers, so when chunks from Section 3 are retrieved the Section 3 summary is
typically co-retrieved — giving the LLM both the specific passage AND a
complete overview of that section's scope, counts, and enumerated items.

This solves two problems together:
  - Multi-page lists ("how many X are there?"): the section summary states
    the exact count and lists every item even though they span many chunks.
  - Made-up terms: the summary is generated from the actual section text, so
    it reproduces terms verbatim rather than paraphrasing.
"""
import logging
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)

_SECTION_PROMPT = """\
You are a document analyst. Read the section text below and produce a dense \
inventory summary for use as a retrieval passage in a knowledge base.

Your summary MUST include:
1. One sentence describing what this section is about.
2. For every enumerable set of items (requirements, stages, phases, members, \
articles, clauses, obligations, roles, criteria, annexes, definitions, etc.): \
state the EXACT total count AND list every item by its name or number. \
If a list is long, include every entry separated by commas.
3. Any key dates, deadlines, durations, thresholds, or numeric limits.

Write in the SAME LANGUAGE as the section text. If the text is Arabic, write \
the entire summary in Arabic and reproduce ALL Arabic terms EXACTLY as they \
appear in the text — do not rephrase or paraphrase any term.

Do not add headings, commentary, or disclaimers — only the inventory content.

---SECTION: {heading}---
{text}
---END---

Inventory summary:"""


def _group_by_section(chunks: list[dict[str, Any]]) -> dict[str, list[dict]]:
    """Map section_heading → ordered list of chunks belonging to it."""
    groups: dict[str, list[dict]] = {}
    for chunk in chunks:
        heading = ((chunk.get("metadata") or {}).get("section_heading") or "").strip()
        groups.setdefault(heading, []).append(chunk)
    return groups


async def _summarize_one_section(
    heading: str,
    section_chunks: list[dict],
    file_name: str,
    chat_llm: "ChatLLM",
    max_chars: int,
) -> str | None:
    text = "\n\n".join(c.get("textContent") or "" for c in section_chunks if c.get("textContent"))
    if not text.strip():
        return None

    truncated = text[:max_chars]
    if len(text) > max_chars:
        logger.debug("[summarizer] section %r truncated from %d to %d chars.", heading, len(text), max_chars)

    prompt = _SECTION_PROMPT.format(heading=heading or file_name, text=truncated)
    messages = [{"role": "user", "content": prompt}]

    reply = await chat_llm.invoke_helper(messages, task="summarize")
    return reply.strip() if reply and reply.strip() else None


async def summarize_sections(
    chunks: list[dict[str, Any]],
    file_name: str,
    chat_llm: "ChatLLM",
    max_chars_per_section: int = 12_000,
    min_chunks_per_section: int = 2,
) -> list[dict[str, Any]]:
    """Generate one section-summary chunk per heading group.

    Returns a list of raw chunk dicts (textContent + metadata, no vector yet).
    Sections with fewer than `min_chunks_per_section` chunks are skipped —
    if only one chunk covers a heading it already IS the full content.
    """
    groups = _group_by_section(chunks)
    results: list[dict[str, Any]] = []

    for heading, section_chunks in groups.items():
        if len(section_chunks) < min_chunks_per_section:
            continue

        meta0 = section_chunks[0].get("metadata") or {}
        source_id = meta0.get("source_file_id", "")
        page_num = meta0.get("page_number", 0)

        try:
            summary = await _summarize_one_section(
                heading, section_chunks, file_name, chat_llm, max_chars_per_section,
            )
        except Exception:
            logger.exception("[summarizer] Failed to summarize section %r in %s.", heading, file_name)
            continue

        if not summary:
            logger.debug("[summarizer] Empty summary for section %r; skipping.", heading)
            continue

        results.append({
            "textContent": summary,
            "metadata": {
                "source_file_id": source_id,
                "file_name": file_name,
                "isactive": True,
                "chunk_type": "section_summary",
                "section_heading": heading,
                "page_number": page_num,
                "uuid": str(uuid.uuid4()),
            },
        })
        logger.debug("[summarizer] Summarized section %r (%d chunks).", heading, len(section_chunks))

    return results
