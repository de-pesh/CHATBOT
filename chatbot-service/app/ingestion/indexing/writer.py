"""Write embedded records to the vector store.

Stamps shared metadata onto each chunk record, inserts into the collection,
ensures the vector index exists, and deactivates any partially-written chunks
on failure so a retry starts clean.

Returns the source_file_id minted for this batch. Callers (ingestion/job.py)
store it on the file row so deleting the file later deletes exactly these chunks.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from app.services.vector.vector_store import VectorStore

logger = logging.getLogger(__name__)


def stamp_metadata(
    chunk_metadata: dict[str, Any],
    caller_metadata: dict[str, Any],
    *,
    record_uuid: str,
    source_file_id: str,
    original_file_path: str,
) -> dict[str, Any]:
    """Merge chunk-level metadata with document-level metadata and shared identifiers.

    Precedence (highest first): shared identifiers → caller_metadata → chunk_metadata.
    Every written chunk gets uuid, source_file_id, original_file_path, and isactive=True.
    """
    return {
        **chunk_metadata,
        **caller_metadata,
        "uuid": record_uuid,
        "source_file_id": source_file_id,
        "original_file_path": original_file_path,
        "isactive": True,
    }


async def write_to_vector_store(
    records: list[dict[str, Any]],
    collection_name: str,
    document_metadata: dict[str, Any],
    file_path: str,
    vector_store: VectorStore,
) -> str:
    """Stamp metadata, insert records, ensure vector index. Returns source_file_id.

    On any insertion failure the written chunks are deactivated so a retry does
    not accumulate orphans beside the new attempt.
    """
    source_file_id = str(uuid.uuid4())

    if not records:
        logger.warning("No records to index from %s — skipping write.", file_path)
        return source_file_id

    for chunk_index, record in enumerate(records):
        record["metadata"] = stamp_metadata(
            record["metadata"],
            document_metadata,
            record_uuid=str(uuid.uuid4()),
            source_file_id=source_file_id,
            original_file_path=file_path,
        )
        record["metadata"]["chunk_index"] = chunk_index

    try:
        inserted_ids, inserted_count = await vector_store.insert_data(
            collection_name=collection_name, data_items=records
        )
        if inserted_ids is None or inserted_count == 0:
            raise RuntimeError(
                f"Vector store returned no inserted IDs for collection '{collection_name}'."
            )
        logger.info(
            "Indexed %d chunks from %s into '%s'.",
            inserted_count, file_path, collection_name,
        )

        if not await vector_store.create_vector_index(collection_name=collection_name):
            raise RuntimeError(
                f"Failed to ensure vector index for collection '{collection_name}'."
            )
    except Exception:
        try:
            await vector_store.deactivate_data_by_source_id(source_file_id, collection_name)
        except Exception as cleanup_err:
            logger.error(
                "Could not deactivate partial chunks for source_file_id=%s: %s",
                source_file_id, cleanup_err,
            )
        raise

    return source_file_id
