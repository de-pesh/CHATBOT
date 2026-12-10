"""Turn a list of text chunks into embeddable records.

Takes the output of a Chunker and returns a list of records ready for the
vector store, with embeddings attached. The embedding call is synchronous
(CPU/network-bound) so callers wrap it in asyncio.to_thread.
"""
from __future__ import annotations

from typing import Any

from app.services.embedding.embedding_service import EmbeddingService


def embed_chunks(
    chunks: list[dict[str, Any]],
    embedding_service: EmbeddingService,
) -> list[dict[str, Any]]:
    """Embed a list of chunks and return indexable records.

    Each chunk is {"text": str, "metadata": dict} (Chunker output).
    Each returned record is {"textContent", "vectorContent", "embeddingModel", "metadata"}.
    Returns an empty list when chunks is empty.
    """
    if not chunks:
        return []

    texts = [c["text"] for c in chunks]
    vectors = embedding_service.generate_embeddings(texts)

    if vectors.ndim != 2 or vectors.shape[0] != len(chunks):
        raise ValueError(
            f"Embedding shape mismatch: expected ({len(chunks)}, dim), got {vectors.shape}."
        )

    return [
        {
            "textContent": chunk["text"],
            "vectorContent": vector.tolist(),
            "embeddingModel": embedding_service.model_id,
            "metadata": chunk["metadata"],
        }
        for chunk, vector in zip(chunks, vectors)
    ]
