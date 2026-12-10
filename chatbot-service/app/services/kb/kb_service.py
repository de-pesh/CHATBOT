"""Vector store operations on the request path: version metadata and soft-delete."""
import logging

from fastapi import HTTPException, status

from app.config import Settings
from app.services.vector.vector_store_factory import create_vector_store

logger = logging.getLogger(__name__)


async def set_document_version(
    settings: Settings, file_id: str, *, is_latest: bool, version_no: int | None = None,
    version_label: str | None = None, document_key: str | None = None,
    collection_name: str | None = None,
) -> str:
    """Stamps version fields onto every chunk of one document. Returns a summary message."""
    target = collection_name or settings.MONGODB_COLLECTION_NAME
    try:
        async with create_vector_store(settings) as store:
            count = await store.update_version_metadata(
                file_id, is_latest=is_latest, version_no=version_no,
                version_label=version_label, document_key=document_key,
                collection_name=target,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("set_document_version failed for file_id %s", file_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Set-latest failed: {e}",
        ) from e
    return f"Updated {count} chunk(s) for file_id={file_id}, is_latest={is_latest}."


async def delete_document(settings: Settings, file_id: str, collection_name: str | None = None) -> str:
    """Hard-deletes one document's chunks from one collection. Returns a summary message.

    Always pass `collection_name` explicitly. Call this once per collection in a loop over
    all language collections (en/ar/mixed, active and disabled) so chunks are found regardless
    of which collection they were indexed into. Omitting it only targets the default English
    active collection and will miss chunks in ar, mixed, or any disabled collection."""
    target = collection_name or settings.MONGODB_COLLECTION_NAME
    try:
        async with create_vector_store(settings) as store:
            count = await store.hard_delete_by_source_id(file_id, collection_name=target)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("delete_document failed for file_id %s", file_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Delete failed: {e}",
        ) from e
    return f"Deleted {count} chunk(s) for file_id={file_id}."
