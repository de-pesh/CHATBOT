import functools
import logging
import re

from app.config import collection_name_for, disabled_collection_name_for, get_settings
from app.controllers.version_controller import sync_quietly
from app.logic.files import extract_blob_path_from_url
from app.models.files import DocumentLanguage, FileCreate, FileInDB, ProcessingStatus
from app.services.db.database_service import DatabaseService
from app.services.db.stored_procedures import ALL_ROWS, StoredProcedures
from app.services.kb import kb_service
from app.services.storage.storage_service import FileStorageService
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)


def _wrap_db_errors(operation: str):
    """Logs an unexpected failure and surfaces it as a 500.

    An `HTTPException` raised deliberately inside the wrapped method (e.g.
    `get_file_by_id`'s 404) passes through untouched - only an exception
    nobody anticipated gets logged and wrapped here, so every FileController
    method does not need to repeat the same try/except.
    """
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except HTTPException:
                raise
            except Exception as e:
                logger.exception(f"Error {operation}: {e}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"An error occurred: {e}",
                ) from e
        return wrapper
    return decorator


class FileController:
    """
    Controller for managing file-related operations.

    This class encapsulates the business logic for creating, retrieving,
    updating, and deleting files, interacting with the database
    service to perform these actions.
    """

    def __init__(self,
            db_service: DatabaseService,
            storage: FileStorageService | None = None,
    ):
        self.db_service = db_service
        self.storage = storage

    async def find_file_id_by_vector_store_file_id(self, vector_store_file_id: str) -> int | None:
        """The ID of the file record that owns this vector-store document (a UUID
        string), or None if no file record references it.

        `filter_files` has no vector_store_file_id parameter, so this scans the active
        file records and matches in Python.
        """
        # Search all files (not just active) so a DISABLED file's UUID can still be found and deleted.
        results = await self.db_service.call_procedure(
            StoredProcedures.FILTER_FILES,
            [None, None, None, None, 1, ALL_ROWS]
        )
        if not results or not results[0]:
            return None
        for row in results[0]:
            if row.get("vector_store_file_id") == vector_store_file_id:
                return int(row["id"])
        return None

    @_wrap_db_errors("creating file record")
    async def create_file(
        self,
        file_data: FileCreate,
        user_id: str,
        vector_store_file_id: str | None = None,
    ) -> FileInDB:
        """Creates a file record and returns it, with its generated ID. `vector_store_file_id` is the
        vector-store document ID, if the file was already pushed into it."""
        results = await self.db_service.call_procedure(
            StoredProcedures.UPSERT_FILE,
            [
                None,
                file_data.name,
                file_data.mimetype,
                file_data.file_path,
                file_data.extracted_text_path,
                True,  # is_active is always True on creation
                vector_store_file_id,
                user_id,
                file_data.document_language.value,
            ],
        )
        if not results or not results[0] or not results[0][0].get('id'):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create file record or retrieve its ID.",
            )

        new_file_id = results[0][0]['id']

        return await self.get_file_by_id(new_file_id)


    @_wrap_db_errors("retrieving file record")
    async def get_file_by_id(self, file_id: int) -> FileInDB:
        """The file record with this ID; raises a 404 HTTPException if there is none."""
        results = await self.db_service.call_procedure(
            StoredProcedures.FILTER_FILES,
            [file_id, None, None, None, 1, 1]
        )
        if not results or not results[0]:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File record not found.")
        return FileInDB(**results[0][0])


    async def update_processing_status(
        self,
        file_id: int,
        processing_status: ProcessingStatus,
        processing_error: str | None = None,
    ) -> None:
        """Updates just the processing_status/processing_error columns.

        Used by kb_worker to report where a file's async parse+index job
        stands (pending -> processing -> completed, or failed with a reason).
        Deliberately separate from upsert_file: kb_worker doesn't have (and
        shouldn't need) the rest of the row to flip a status flag.
        """
        await self.db_service.call_procedure(
            StoredProcedures.UPDATE_FILE_PROCESSING_STATUS,
            [file_id, processing_status.value, processing_error],
        )


    @_wrap_db_errors("retrieving all file records")
    async def get_all_files(self) -> list[FileInDB]:
        """All file records (active and disabled)."""
        results = await self.db_service.call_procedure(
            StoredProcedures.FILTER_FILES,
            [None, None, None, None, 1, ALL_ROWS]
        )
        if not results or not results[0]:
            return []

        return [FileInDB(**file_data) for file_data in results[0]]


    @_wrap_db_errors("deleting file record")
    async def delete_file(self, file_id: int, user_id: str) -> dict:
        """Deletes a file record by its ID, then its knowledge-base document and stored file.
        Raises a 404 HTTPException if there is no such record."""
        file_details = await self.get_file_by_id(file_id)

        await self.db_service.call_procedure(
            StoredProcedures.DELETE_FILE,
            [file_id, user_id]
        )
        chunks_deleted = 0
        if file_details.vector_store_file_id:
            # Best effort: the SQL record is already gone, and failing the
            # whole delete because the vector store is unreachable would
            # leave the caller with no way to retry.
            #
            # Scan ALL language collections (en, ar, mixed) in both active and
            # disabled variants.  The file's document_language in SQL may differ
            # from where chunks actually landed (e.g. language detected during
            # indexing vs. a later SQL update), so targeting only the declared
            # language leaves chunks in other collections orphaned and still
            # searchable.
            try:
                settings = get_settings()
                vsid = file_details.vector_store_file_id
                for _lang in ("en", "ar", "mixed"):
                    for col in (collection_name_for(_lang, settings), disabled_collection_name_for(_lang, settings)):
                        result_msg = await kb_service.delete_document(settings, vsid, collection_name=col)
                        m = re.search(r"Deleted (\d+) chunk", result_msg)
                        if m:
                            chunks_deleted += int(m.group(1))
                logger.info(
                    "delete_file: removed %d chunk(s) for file %s (vsid=%s) across all collections.",
                    chunks_deleted, file_id, vsid,
                )
            except Exception as e:
                mongo_error = (
                    f"SQL record deleted but removing chunks for vector_store_file_id="
                    f"{file_details.vector_store_file_id} from MongoDB failed: {e}"
                )
                logger.error(
                    "delete_file: file %s — %s", file_id, mongo_error, exc_info=True
                )
                return {
                    "message": f"File record {file_id} deleted successfully.",
                    "chunks_deleted": chunks_deleted,
                    "mongo_warning": mongo_error,
                }
        # If the deleted file was the latest version, the one before it becomes the latest again.
        # No collection_name: sync_document will stamp all language collections so is_latest is
        # correct even when the chunks' actual collection differs from document_language in SQL.
        _settings = get_settings()
        await sync_quietly(self.db_service, _settings, file_details.document_key)
        _doc_lang = (file_details.document_language or DocumentLanguage.EN).value
        if _doc_lang in (DocumentLanguage.AR.value, DocumentLanguage.MIXED.value):
            try:
                from app.services.terminology_store import delete_terms
                await delete_terms(_settings, file_id)
            except Exception as e:
                logger.warning(f"File {file_id} deleted, but removing its Arabic terminology failed: {e}")
        if self.storage and file_details.file_path:
            # Without this the stored object is left behind: on Azure that leaks
            # blobs; on a persistent volume it fills a fixed-size PVC.
            # Best effort, like the vector removal above.
            try:
                await self.storage.delete_file(
                    extract_blob_path_from_url(file_details.file_path)
                )
                logger.info(f"Removed stored file for file_id {file_id}.")
            except Exception as e:
                logger.warning(
                    f"File {file_id} deleted, but removing it from the file "
                    f"store failed: {e}"
                )
        return {"message": f"File record {file_id} deleted successfully.", "chunks_deleted": chunks_deleted}