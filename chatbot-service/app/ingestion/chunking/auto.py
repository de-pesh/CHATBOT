"""AutoChunker: picks the right chunker based on document content.

Rule:
  ATX headings found in the text  →  HeadingChunker
  No ATX headings                  →  SlidingChunker

This means PDF pages, DOCX, PPTX, XLSX, HTML, and vision LLM output (all
produce # headings) get structure-preserving splits. Plain text, .eml, and
.msg get the sliding window.

by_page is forwarded to SlidingChunker when the sliding path is taken.
HeadingChunker always extracts page numbers from "# Page N" headings itself,
so by_page has no effect on the heading path.
"""
from __future__ import annotations

import re
from typing import Any

from app.config import Settings
from app.ingestion.chunking.heading import HeadingChunker
from app.ingestion.chunking.sliding import SlidingChunker

_HEADING_RE = re.compile(r"(?m)^#{1,6} .+$")


class AutoChunker:
    """Dispatches to HeadingChunker or SlidingChunker based on text content."""

    def __init__(self, chunk_size: int, chunk_overlap: int, by_page: bool = False):
        self._heading = HeadingChunker(chunk_size, chunk_overlap)
        self._sliding = SlidingChunker(chunk_size, chunk_overlap, by_page=by_page)

    def split(self, text: str) -> list[dict[str, Any]]:
        if _HEADING_RE.search(text):
            return self._heading.split(text)
        return self._sliding.split(text)


def make_chunker(settings: Settings, by_page: bool = False) -> AutoChunker:
    """Build an AutoChunker from application settings."""
    return AutoChunker(
        chunk_size=settings.CHUNK_SIZE,
        chunk_overlap=settings.CHUNK_OVERLAP,
        by_page=by_page,
    )
