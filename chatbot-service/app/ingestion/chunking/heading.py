"""Heading-based chunker for ATX-markdown documents.

Splits at every # heading boundary so each chunk contains exactly one section.
Sections longer than chunk_size are sub-split with a sliding window; the heading
is prepended to every sub-chunk that does not already carry it.

Metadata added per chunk:
  - section_heading: the ATX heading that opened this chunk (empty string when
    the document has a preamble before its first heading)
  - page_number: an int when the heading came from a "# Page N" heading (PDF)
  - control_ids: GRC control IDs found in the chunk text
    (NIST 800-53, ISO 27001, SOC 2, PCI-DSS)
  - arabic_refs: Arabic article/clause/criterion references found in the chunk
    (e.g. "المادة 3", "البند 2.1", or Arabic-Indic dotted numerals like "١.٢.٣")
"""
from __future__ import annotations

import re
from typing import Any

from langchain_text_splitters import RecursiveCharacterTextSplitter

# ---------------------------------------------------------------------------
# GRC control ID extraction (English frameworks)
# ---------------------------------------------------------------------------
_CONTROL_ID_RE = re.compile(
    r"\b("
    r"[A-Z]{2,4}-\d+(?:\.\d+)*"                      # NIST 800-53: AC-1, SA-3.1
    r"|A\.\d{1,2}\.\d{1,2}(?:\.\d+)*"                # ISO 27001:   A.9.1.1
    r"|CC\d+\.\d+"                                     # SOC 2:       CC6.1
    r"|(?:Req(?:uirement)?\.?\s*)\d+\.\d+(?:\.\d+)*"  # PCI-DSS:     Req 8.1.1
    r")\b"
)

# ---------------------------------------------------------------------------
# Arabic article / clause / criterion reference extraction
# ---------------------------------------------------------------------------
# Anchored to explicit Arabic governance terms to avoid false positives on
# version numbers, percentages, or dates.
_ARABIC_REF_RE = re.compile(
    r"(?:"
    r"(?:المادة|البند|المعيار|الفقرة|المحور|الركيزة|الضابط|المتطلب|المبدأ"
    r"|الملحق|الجدول|النموذج|البُعد|الركن)"
    r"\s+\d+(?:[.\-/]\d+)*"       # Arabic term + Western numeral (dotted, hyphenated, or slashed)
    r"|[٠-٩]+(?:\.[٠-٩]+){1,3}"  # Arabic-Indic dotted numerals: ١.٢.٣
    r")"
)

_HEADING_RE = re.compile(r"(?m)^(#{1,6} .+)$")
_PAGE_HEADING_RE = re.compile(r"^# Page (\d+)$")
_TABLE_LINE_RE = re.compile(r"^\s*\|")


def _extract_control_ids(text: str) -> list[str]:
    """Deduplicated list of GRC control IDs found in `text`, order-preserving."""
    return list(dict.fromkeys(_CONTROL_ID_RE.findall(text)))


def _extract_arabic_refs(text: str) -> list[str]:
    """Deduplicated list of Arabic article/clause/criterion references, order-preserving."""
    return list(dict.fromkeys(_ARABIC_REF_RE.findall(text)))


def _atomic_blocks(body: str) -> list[tuple[str, bool]]:
    """Parse a section body into (block_text, is_table) pairs.

    A contiguous run of pipe-starting lines is one table block; everything
    else is a paragraph block. Table blocks are never split at character
    positions regardless of size.
    """
    blocks: list[tuple[str, bool]] = []
    pending: list[str] = []
    in_table = False

    def _flush() -> None:
        text = "\n".join(pending).strip()
        if text:
            blocks.append((text, in_table))
        pending.clear()

    for line in body.split("\n"):
        is_tbl = bool(_TABLE_LINE_RE.match(line))
        if is_tbl != in_table:
            _flush()
            in_table = is_tbl
        pending.append(line)
    _flush()
    return blocks


def _split_section_structurally(
    heading: str, body: str, splitter, chunk_size: int
) -> list[str]:
    """Split a section into chunks that never cut inside a markdown table row.

    Algorithm:
    1. Parse the body into atomic blocks: a contiguous table region (all | lines)
       is one block; paragraph text is another.
    2. Tables are kept whole even when they exceed chunk_size — a large table is
       better than a table split mid-row.
    3. Oversized paragraph blocks are sub-split with the recursive splitter.
    4. Blocks are packed greedily into chunks that stay within chunk_size.
    5. Every chunk starts with the section heading.
    """
    prefix = f"{heading}\n" if heading else ""
    prefix_len = len(prefix)
    blocks = _atomic_blocks(body)

    # Expand oversized paragraph blocks; keep tables whole.
    pieces: list[str] = []
    for text, is_table in blocks:
        if not is_table and len(text) > chunk_size - prefix_len:
            pieces.extend(splitter.split_text(text))
        else:
            pieces.append(text)

    # Greedy packing
    result: list[str] = []
    current: list[str] = []
    current_len = prefix_len

    for piece in pieces:
        piece_len = len(piece) + 2  # +2 for the "\n\n" joiner
        if current and current_len + piece_len > chunk_size:
            result.append(prefix + "\n\n".join(current))
            current = [piece]
            current_len = prefix_len + piece_len
        else:
            current.append(piece)
            current_len += piece_len

    if current:
        result.append(prefix + "\n\n".join(current))

    return result or [prefix + body.strip()]


class HeadingChunker:
    """Splits ATX-markdown text at heading boundaries.

    Each section (heading + body) becomes one chunk. Sections longer than
    chunk_size are sub-split while keeping the heading in every sub-chunk.
    """

    def __init__(self, chunk_size: int, chunk_overlap: int):
        if not 0 <= chunk_overlap < chunk_size:
            raise ValueError(
                f"chunk_overlap ({chunk_overlap}) must be ≥ 0 and < chunk_size ({chunk_size})."
            )
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size, chunk_overlap=chunk_overlap
        )

    def split(self, text: str) -> list[dict[str, Any]]:
        """Split `text` at ATX heading boundaries."""
        sections: list[tuple[str, str, int | None]] = []
        current_heading = ""
        current_parts: list[str] = []
        current_page: int | None = None

        for line in text.splitlines(keepends=True):
            stripped = line.rstrip()
            if _HEADING_RE.match(stripped):
                if current_heading or current_parts:
                    sections.append((current_heading, "".join(current_parts), current_page))
                page_match = _PAGE_HEADING_RE.match(stripped)
                current_page = int(page_match.group(1)) if page_match else current_page
                current_heading = stripped
                current_parts = []
            else:
                current_parts.append(line)

        if current_heading or current_parts:
            sections.append((current_heading, "".join(current_parts), current_page))

        chunks: list[dict[str, Any]] = []
        for heading, body, page in sections:
            body_stripped = body.strip()
            if not heading and not body_stripped:
                continue
            if len((f"{heading}\n{body_stripped}" if heading else body_stripped)) <= self._chunk_size:
                sub_texts = [f"{heading}\n{body_stripped}".strip() if heading else body_stripped]
            else:
                sub_texts = _split_section_structurally(heading, body_stripped, self._splitter, self._chunk_size)
            for sub in sub_texts:
                if not sub.strip():
                    continue
                metadata: dict[str, Any] = {"section_heading": heading}
                if page is not None:
                    metadata["page_number"] = page
                control_ids = _extract_control_ids(sub)
                if control_ids:
                    metadata["control_ids"] = control_ids
                arabic_refs = _extract_arabic_refs(sub)
                if arabic_refs:
                    metadata["arabic_refs"] = arabic_refs
                chunks.append({"text": sub, "metadata": metadata})
        return chunks
