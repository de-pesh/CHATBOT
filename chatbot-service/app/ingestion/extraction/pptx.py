"""PPTX/PPT extractor using python-pptx.

Produces ATX-markdown output: each slide's title placeholder becomes a ## heading,
body text follows as paragraphs. Slides with no title get a ## Slide N heading.
"""
from __future__ import annotations

import asyncio
import io
import logging

logger = logging.getLogger(__name__)


async def extract_pptx(raw: bytes, vision, suffix: str) -> str:
    """Extract text from PPTX with slide titles as ## headings."""
    from pptx import Presentation

    def _extract() -> str:
        prs = Presentation(io.BytesIO(raw))
        sections: list[str] = []

        for i, slide in enumerate(prs.slides, start=1):
            title: str | None = None
            body_lines: list[str] = []

            for shape in slide.shapes:
                if not shape.has_text_frame:
                    continue
                text = shape.text_frame.text.strip()
                if not text:
                    continue
                # Placeholder idx 0 is the title.
                if (
                    hasattr(shape, "placeholder_format")
                    and shape.placeholder_format is not None
                    and shape.placeholder_format.idx == 0
                ):
                    title = text
                else:
                    body_lines.append(text)

            heading = f"## {title}" if title else f"## Slide {i}"
            body = "\n\n".join(body_lines)
            sections.append(f"{heading}\n\n{body}".strip() if body else heading)

        if not sections:
            raise ValueError("python-pptx found no extractable text in this document.")
        return "\n\n".join(sections)

    return await asyncio.to_thread(_extract)
