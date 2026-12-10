"""Sliding-window chunker for plain text, e-mail, and other non-markdown formats.

Uses LangChain's RecursiveCharacterTextSplitter. When by_page is True the text
is split on PAGE_BREAK first (the delimiter the PDF extractor writes between
pages), and each resulting chunk carries a page_number in its metadata.
"""
from __future__ import annotations

from typing import Any

from app.ingestion.extraction.router import PAGE_BREAK
from langchain_text_splitters import RecursiveCharacterTextSplitter


class SlidingChunker:
    """Splits plain text with a fixed-size sliding window.

    by_page=True: split on PAGE_BREAK first, number each page, then chunk.
    by_page=False: treat the whole text as one block.
    """

    def __init__(self, chunk_size: int, chunk_overlap: int, by_page: bool = False):
        if not 0 <= chunk_overlap < chunk_size:
            raise ValueError(
                f"chunk_overlap ({chunk_overlap}) must be ≥ 0 and < chunk_size ({chunk_size})."
            )
        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size, chunk_overlap=chunk_overlap
        )
        self._by_page = by_page

    def split(self, text: str) -> list[dict[str, Any]]:
        """Split `text` into overlapping fixed-size chunks."""
        pages = text.split(PAGE_BREAK) if self._by_page else [text]
        chunks: list[dict[str, Any]] = []
        for page_number, page_text in enumerate(pages, start=1):
            if not page_text.strip():
                continue
            metadata: dict[str, Any] = {"page_number": page_number} if self._by_page else {}
            for chunk_text in self._splitter.split_text(page_text):
                chunks.append({"text": chunk_text, "metadata": metadata})
        return chunks
