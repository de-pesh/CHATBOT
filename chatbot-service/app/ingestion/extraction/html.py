"""HTML/HTM extractor using BeautifulSoup.

Produces ATX-markdown output: h1–h6 elements become # through ###### headings,
paragraph and list elements become plain text. Scripts, styles, and metadata
are stripped before processing.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

_ATX = {
    "h1": "#",
    "h2": "##",
    "h3": "###",
    "h4": "####",
    "h5": "#####",
    "h6": "######",
}


async def extract_html(raw: bytes, vision, suffix: str) -> str:
    """Extract readable text from HTML, mapping h1–h6 to ATX markdown headings."""
    from bs4 import BeautifulSoup

    def _extract() -> str:
        soup = BeautifulSoup(raw, "lxml")
        for tag in soup(["script", "style", "meta", "link", "noscript"]):
            tag.decompose()

        lines: list[str] = []
        for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "td", "th"]):
            text = el.get_text(" ", strip=True)
            if not text:
                continue
            prefix = _ATX.get(el.name, "")
            lines.append(f"{prefix} {text}" if prefix else text)

        if not lines:
            raise ValueError("BeautifulSoup found no extractable text in this document.")
        return "\n\n".join(lines)

    return await asyncio.to_thread(_extract)
