"""PDF extractor using pdfplumber (text + table extraction).

Produces ATX-markdown output so the heading-based chunker preserves section
structure. Each page gets a # Page N heading. Within each page, lines whose
average font size is significantly larger than the page body size are emitted
as ## headings so the HeadingChunker can split at logical Arabic section
boundaries (articles, clauses, chapters) rather than only at page boundaries.

Tables are interleaved at their actual vertical position in the text flow,
not appended after all the page text. This keeps criteria tables immediately
under their section heading instead of floating to the bottom of the page.

Arabic text: each line's words are sorted right-to-left when the majority of
characters are Arabic Unicode, so reading order matches the visual document.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from typing import Any

logger = logging.getLogger(__name__)

# Matches Arabic Unicode block characters (Basic Arabic, Supplement, Extended-A)
_ARABIC_RE = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿ]")

# Minimum font size to consider (filters out invisible/zero-size chars)
_MIN_FONT_SIZE = 4.0

# A line is a heading when its average font size >= body_size * this ratio
_HEADING_SIZE_RATIO = 1.25
# Or >= body_size * this ratio AND the font name contains "bold"
_BOLD_HEADING_RATIO = 1.1


def _is_rtl_line(text: str) -> bool:
    """True when >30 % of non-space characters are Arabic."""
    stripped = text.replace(" ", "")
    if not stripped:
        return False
    return sum(1 for c in stripped if _ARABIC_RE.match(c)) / len(stripped) > 0.3


# ة (U+0629, taa marbuta) is a word-ending character in Arabic.  When a PDF
# stores Arabic text in visual order (each word's bytes are LTR rather than
# logical RTL), the last character of a word appears first.  If more than 10 %
# of multi-character Arabic words start with ة, the page is visually encoded.
_TAA_MARBUTA = "ة"


def _has_visual_arabic(word_texts: list[str]) -> bool:
    arabic_words = [w for w in word_texts if _ARABIC_RE.search(w) and len(w) >= 2]
    if len(arabic_words) < 8:
        return False
    return sum(1 for w in arabic_words if w[0] == _TAA_MARBUTA) / len(arabic_words) > 0.10


def _fix_visual_word(text: str) -> str:
    """Reverse characters in an Arabic token (visual → logical Unicode order)."""
    return text[::-1] if _ARABIC_RE.search(text) else text


def _fix_visual_cell(cell: str) -> str:
    """Apply per-token visual fix to a table cell string."""
    if not _ARABIC_RE.search(cell):
        return cell
    return " ".join(_fix_visual_word(tok) for tok in cell.split())


def _table_to_markdown(rows: list, visual_arabic: bool = False) -> str:
    if not rows:
        return ""
    md: list[str] = []
    for i, row in enumerate(rows):
        cells = []
        for c in row:
            cell = unicodedata.normalize("NFC", str(c or "").replace("\n", " ").strip())
            if visual_arabic:
                cell = _fix_visual_cell(cell)
            cells.append(cell)
        md.append("| " + " | ".join(cells) + " |")
        if i == 0:
            md.append("|" + "|".join([" --- " for _ in cells]) + "|")
    return "\n".join(md)


def _body_font_size(words: list[dict]) -> float:
    """Mode of rounded font sizes across all words; 0 when unavailable."""
    sizes = [
        round(w.get("size", 0) * 2) / 2
        for w in words
        if w.get("size", 0) > _MIN_FONT_SIZE
    ]
    if not sizes:
        return 0.0
    return Counter(sizes).most_common(1)[0][0]


def _word_in_any_table(w: dict, bboxes: list[tuple]) -> bool:
    for x0, top, x1, bottom in bboxes:
        if (
            w["x0"] >= x0 - 2
            and w["top"] >= top - 2
            and w["x1"] <= x1 + 2
            and w["bottom"] <= bottom + 2
        ):
            return True
    return False


def _merge_into_paragraphs(parts: list[str]) -> list[str]:
    """Merge consecutive plain-text lines into one paragraph block.

    Heading lines (## ...) and table lines (| ...) always break the paragraph.
    Plain lines are joined with a space — correct for both Arabic and Latin text
    since pdfplumber already splits cleanly at word boundaries.
    """
    result: list[str] = []
    current: list[str] = []

    def _flush() -> None:
        if current:
            result.append(" ".join(current))
            current.clear()

    for part in parts:
        if part.startswith("## ") or part.startswith("|"):
            _flush()
            result.append(part)
        else:
            current.append(part)

    _flush()
    return result


def _extract_page(page) -> list[str]:
    """Return ordered markdown blocks for one page: headings, body text, tables."""
    # Request font metadata alongside words so we can detect headings
    words: list[dict] = page.extract_words(
        extra_attrs=["fontname", "size"],
        x_tolerance=3,
        y_tolerance=3,
    )
    found_tables = page.find_tables()
    table_bboxes = [t.bbox for t in found_tables]

    if not words and not found_tables:
        # Last resort: plain extract_text (no heading detection, no table order)
        text = page.extract_text()
        if text and text.strip():
            text = unicodedata.normalize("NFC", text)
            return [text.strip()]
        return []

    body_size = _body_font_size(words)

    # Detect visual (non-logical) Arabic encoding: each word's characters are
    # stored in left-to-right display order rather than right-to-left logical
    # order.  We detect this by checking how many Arabic words start with ة
    # (taa marbuta), which is exclusively a word-ending character in correct
    # Arabic.  If >10 % of words do, the page uses visual encoding and we must
    # reverse each Arabic token's characters to restore searchable Unicode text.
    visual_arabic = _has_visual_arabic([w["text"] for w in words])

    # Group non-table words into y-buckets (3 px tolerance = one line)
    lines_by_y: dict[float, list[dict]] = defaultdict(list)
    for w in words:
        if not _word_in_any_table(w, table_bboxes):
            y_key = round(w["top"] / 3) * 3
            lines_by_y[y_key].append(w)

    # Build a unified event stream sorted by vertical position
    events: list[tuple[float, str, Any]] = []
    for y, line_words in lines_by_y.items():
        events.append((y, "line", line_words))
    for tbl in found_tables:
        events.append((tbl.bbox[1], "table", tbl))
    events.sort(key=lambda e: e[0])

    raw_parts: list[str] = []
    for _, etype, content in events:
        if etype == "table":
            md = _table_to_markdown(content.extract(), visual_arabic=visual_arabic)
            if md:
                raw_parts.append(md)
        else:
            line_words: list[dict] = content
            # Determine reading order for this line
            raw_text = " ".join(w["text"] for w in line_words)
            is_rtl = _is_rtl_line(raw_text)
            sorted_words = sorted(
                line_words, key=lambda w: w["x0"], reverse=is_rtl
            )
            if visual_arabic:
                tokens = [_fix_visual_word(w["text"]) for w in sorted_words]
            else:
                tokens = [w["text"] for w in sorted_words]
            # NFC normalization composes combining characters (e.g. Hamza diacritics
            # stored separately in the PDF) into their canonical precomposed form,
            # preventing garbled Arabic like "بالصل" instead of "باألصل".
            line_text = " ".join(unicodedata.normalize("NFC", t) for t in tokens).strip()
            if not line_text:
                continue
            # Heading detection from font size
            avg_size = sum(w.get("size", 0) for w in line_words) / len(line_words)
            is_bold = any(
                "bold" in w.get("fontname", "").lower() for w in line_words
            )
            if body_size > 0 and (
                avg_size >= body_size * _HEADING_SIZE_RATIO
                or (avg_size >= body_size * _BOLD_HEADING_RATIO and is_bold)
            ):
                raw_parts.append(f"## {line_text}")
            else:
                raw_parts.append(line_text)

    return _merge_into_paragraphs(raw_parts)


async def extract_pdf(raw: bytes, vision, suffix: str) -> str:
    """Extract text and tables from a PDF.

    Per page:
    - Words are grouped into lines; font size relative to the page body size
      determines whether a line is a ## heading or body text.
    - Tables are detected and inserted at their actual vertical position in the
      text, not appended at the end.
    - Arabic lines are word-sorted right-to-left.
    Each page is wrapped in a # Page N heading for the heading-based chunker.
    """
    import pdfplumber

    def _extract() -> str:
        parts: list[str] = []
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                try:
                    page_parts = _extract_page(page)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("pdfplumber page %d extraction failed: %s", i, exc)
                    page_parts = []
                    text = page.extract_text()
                    if text and text.strip():
                        page_parts = [unicodedata.normalize("NFC", text).strip()]
                if page_parts:
                    parts.append(f"# Page {i}\n\n" + "\n\n".join(page_parts))

        if not parts:
            raise ValueError("pdfplumber found no extractable text in this document.")
        return "\n\n".join(parts)

    return await asyncio.to_thread(_extract)
