"""Chunker protocol: the interface every chunker implements.

A chunker takes the extracted text of a document and returns a flat list of
chunks. Each chunk is a dict with two keys:
    "text"     — the chunk's text content
    "metadata" — a dict of chunk-level metadata (page_number, section_heading,
                 control_ids, …) that gets merged with document-level metadata
                 before the chunk is indexed.
"""
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Chunker(Protocol):
    def split(self, text: str) -> list[dict[str, Any]]:
        """Split `text` into chunks, each as {"text": str, "metadata": dict}."""
        ...
