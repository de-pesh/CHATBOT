"""XLSX extractor using openpyxl.

Produces ATX-markdown output: each worksheet becomes a ## SheetName heading
followed by pipe-delimited rows.
"""
from __future__ import annotations

import asyncio
import io
import logging

logger = logging.getLogger(__name__)


async def extract_xlsx(raw: bytes, vision, suffix: str) -> str:
    """Extract text from XLSX, one ## heading per sheet followed by pipe-delimited rows."""
    import openpyxl

    def _extract() -> str:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        sections: list[str] = []

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[str] = []
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) if c is not None else "" for c in row]
                if any(c.strip() for c in cells):
                    rows.append(" | ".join(cells))
            if rows:
                sections.append(f"## {sheet_name}\n\n" + "\n".join(rows))

        wb.close()
        if not sections:
            raise ValueError("openpyxl found no extractable text in this document.")
        return "\n\n".join(sections)

    return await asyncio.to_thread(_extract)
