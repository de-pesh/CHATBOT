"""Route file bytes to the right extractor by extension, then validate the result.

Flow for a caller:
1. `extract = route(suffix)` — raises ValueError for unsupported extensions.
2. `text = await extract(raw, vision, suffix)` — runs the format-specific extractor.
3. `has_text(text)` — sanity-check: returns False for all-whitespace or scan-only output.
4. `blank_page_share(text)` — optional scan-quality check on page-structured output.

The validation helpers (PAGE_BREAK, has_text, blank_page_share) live here because
the job that orchestrates extraction (ingestion/job.py) needs them alongside the
dispatch table. Chunking also uses PAGE_BREAK to split pages; it imports it from here.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.ingestion.extraction.docx import extract_docx
from app.ingestion.extraction.html import extract_html
from app.ingestion.extraction.image import extract_image
from app.ingestion.extraction.pdf import extract_pdf
from app.ingestion.extraction.plain import extract_eml, extract_msg, extract_txt
from app.ingestion.extraction.pptx import extract_pptx
from app.ingestion.extraction.xlsx import extract_xlsx

# (raw bytes, vision client, lowercased extension) → extracted text
Extractor = Callable[[bytes, Any, str], Awaitable[str]]

# Delimiter written between pages by the PDF extractor so chunking can split them.
# The heading-based chunker ignores it; the sliding-window chunker uses it.
_RULE = "-" * 50
PAGE_BREAK = f"\n\n{_RULE}\n\n"

EXTRACTORS: dict[str, Extractor] = {
    ".pdf":  extract_pdf,
    ".docx": extract_docx,
    ".doc":  extract_docx,
    ".pptx": extract_pptx,
    ".ppt":  extract_pptx,
    ".xlsx": extract_xlsx,
    ".html": extract_html,
    ".htm":  extract_html,
    ".png":  extract_image,
    ".jpeg": extract_image,
    ".jpg":  extract_image,
    ".webp": extract_image,
    ".txt":  extract_txt,
    ".eml":  extract_eml,
    ".msg":  extract_msg,
}

# Extensions whose extractors produce ATX-markdown (stored as .md).
MARKDOWN_SUFFIXES = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".html", ".htm"}
VISION_SUFFIXES = {".png", ".jpeg", ".jpg", ".webp"}


def route(suffix: str) -> Extractor:
    """Return the extractor for `suffix`, or raise ValueError if unsupported."""
    extractor = EXTRACTORS.get(suffix.lower())
    if extractor is None:
        raise ValueError(
            f"File extension {suffix!r} is not supported. "
            f"Supported: {', '.join(sorted(EXTRACTORS))}."
        )
    return extractor


def has_text(text: str) -> bool:
    """True when extracted text holds anything besides whitespace.

    A scan whose pages are all blank is nothing but PAGE_BREAK rules; this
    correctly returns False for it.
    """
    return bool(text.replace(PAGE_BREAK, "").strip())


def blank_page_share(text: str) -> tuple[int, int]:
    """(blank page count, total page count) of page-structured extracted text.

    Returns (0, 0) when the text has no page structure (no PAGE_BREAK markers).
    A page is blank when nothing but whitespace remains after splitting.
    The trailing empty string left by the last PAGE_BREAK is not counted as a page.
    """
    if PAGE_BREAK not in text:
        return 0, 0
    pages = text.split(PAGE_BREAK)
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    return sum(1 for p in pages if not p.strip()), len(pages)
