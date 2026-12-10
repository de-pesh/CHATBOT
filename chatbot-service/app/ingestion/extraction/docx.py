"""DOCX/DOC extractor using python-docx.

Produces ATX-markdown output: Word heading styles become # / ## / ### headings,
everything else stays as a paragraph. Tables are rendered as proper pipe-delimited
markdown tables (| col | col |) in the order they appear in the document, so each
table stays immediately after its preceding section heading rather than being
appended after all paragraphs.
"""
from __future__ import annotations

import asyncio
import io
import logging

logger = logging.getLogger(__name__)


def _render_para(para) -> str | None:
    text = para.text.strip()
    if not text:
        return None
    style = para.style.name if para.style else ""
    if style.startswith("Heading 1"):
        return f"# {text}"
    if style.startswith("Heading 2"):
        return f"## {text}"
    if style.startswith("Heading 3"):
        return f"### {text}"
    if style.startswith("Heading"):
        return f"#### {text}"
    return text


def _render_table(table) -> str:
    """Render a python-docx Table as a proper markdown table (| cell | … |)."""
    rows: list[str] = []
    for i, row in enumerate(table.rows):
        cells = [cell.text.replace("\n", " ").strip() for cell in row.cells]
        rows.append("| " + " | ".join(cells) + " |")
        if i == 0:
            rows.append("|" + "|".join(" --- " for _ in cells) + "|")
    return "\n".join(rows)


async def extract_docx(raw: bytes, vision, suffix: str) -> str:
    """Extract text from DOCX preserving document order: tables appear immediately
    after the paragraph/heading they follow, not at the end of the document."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph as DocxParagraph

    def _extract() -> str:
        doc = Document(io.BytesIO(raw))
        lines: list[str] = []

        for child in doc.element.body:
            tag = child.tag
            if tag == qn("w:p"):
                rendered = _render_para(DocxParagraph(child, doc))
                if rendered:
                    lines.append(rendered)
            elif tag == qn("w:tbl"):
                rendered = _render_table(DocxTable(child, doc))
                if rendered:
                    lines.append(rendered)

        if not lines:
            raise ValueError("python-docx found no extractable text in this document.")
        return "\n\n".join(lines)

    return await asyncio.to_thread(_extract)
