import hashlib
import logging
import re
from datetime import date
from io import BytesIO
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.config import Settings, collection_name_for, disabled_collection_name_for, get_settings
from app.controllers.comparison_controller import generate_comparison
from app.controllers.file_controller import FileController
from app.controllers.version_controller import stamp_upload, sync_quietly
from app.dependencies import (
    CurrentUserDep,
    get_chatbot_queue,
    get_db_service,
    get_file_storage_service,
    get_kb_catalog,
    require_admin,
)
from app.services.llm.chat_llm import ChatLLM, get_chat_llm
from app.services.vector.search_runtime import SearchRuntime, get_search_runtime
from app.logic.audit import (
    ACTION_FILE_DELETE,
    ACTION_FILE_DUPLICATE,
    ACTION_FILE_REINDEX,
    ACTION_FILE_UPLOAD,
    record_audit,
)
from app.logic.files import (
    classify_file_id,
    extract_blob_path_from_url,
    is_supported_extension,
    max_upload_bytes,
    stored_name,
    upload_problem,
)
from app.logic.http import attachment_disposition
from app.logic.versions import VERSION_LABEL_PATTERN
from app.models.files import DocumentLanguage, FileCreate, FileLifecycleStatus, FileResponse, FileStatusResponse, ProcessingStatus
from app.services.db.database_service import DatabaseService
from app.services.db.stored_procedures import StoredProcedures
from app.services.kb import kb_service
from app.services.queue.queue_service import MessageQueueService
from app.services.storage.storage_service import FileStorageService

logger = logging.getLogger(__name__)
router = APIRouter()


async def _find_duplicate(db_service: DatabaseService, content_hash: str) -> dict | None:
    try:
        result = await db_service.call_procedure(StoredProcedures.FIND_FILE_BY_CONTENT_HASH, [content_hash])
    except Exception:
        logger.warning("Duplicate check failed; accepting the upload.", exc_info=True)
        return None
    rows = result[0] if result else []
    return rows[0] if rows else None


async def _remember_hash(db_service: DatabaseService, file_id: int, content_hash: str) -> None:
    try:
        await db_service.call_procedure(StoredProcedures.SET_FILE_CONTENT_HASH, [file_id, content_hash])
    except Exception:
        logger.warning("Could not store the content hash of file %s.", file_id, exc_info=True)


@router.post(
    "/",
    response_model=list[FileResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Upload files and create file records",
    description=(
        "Uploads one or more files to blob storage and creates corresponding file "
        "records in the database. Parsing and indexing happen off the request path: "
        "vector_store_file_id and extracted_text_path are null on the returned record until kb_worker "
        "finishes the job - poll GET /files/{file_id}/status to see it progress."
    ),
    dependencies=[Depends(require_admin)],
)
async def create_files(
    current_user: CurrentUserDep,
    files: list[UploadFile] = File(...),
    allow_duplicate: bool = Query(False, description="Upload a file whose content is already in the knowledge base anyway."),
    version_label: str | None = Query(None, max_length=50, pattern=VERSION_LABEL_PATTERN),
    document_key: str | None = Query(None, max_length=200),
    effective_date: date | None = Query(None, description="When this version takes effect (YYYY-MM-DD)."),
    document_language: DocumentLanguage = Query(DocumentLanguage.EN),
    db_service: DatabaseService = Depends(get_db_service),
    file_storage_service: FileStorageService = Depends(get_file_storage_service),
    chatbot_queue: MessageQueueService = Depends(get_chatbot_queue),
    settings: Settings = Depends(get_settings),
) -> list[FileResponse]:
    controller = FileController(db_service, file_storage_service)
    size_limit = max_upload_bytes(settings.MAX_UPLOAD_SIZE_MB)
    file_responses = []
    for file in files:
        filename = file.filename or "unnamed"
        if not is_supported_extension(filename, settings.ALLOWED_UPLOAD_EXTENSIONS):
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=f"Unsupported extension for {filename}.",
            )

        too_large = HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"{filename} is larger than the maximum upload size of {settings.MAX_UPLOAD_SIZE_MB} MB.",
        )
        if file.size is not None and file.size > size_limit:
            raise too_large
        file_contents = await file.read()
        if len(file_contents) > size_limit:
            raise too_large
        if (problem := upload_problem(filename, file_contents)) is not None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)
        content_hash = hashlib.sha256(file_contents).hexdigest()
        if not allow_duplicate and (existing := await _find_duplicate(db_service, content_hash)) is not None:
            await record_audit(
                db_service, current_user.email, ACTION_FILE_DUPLICATE, filename, "refused",
                {"existing_file_id": existing["id"], "existing_name": existing["name"]},
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{filename} has the same content as '{existing['name']}' (file {existing['id']}). "
                       "Delete that one first, or upload again with allow_duplicate=true.",
            )
        file_url = await file_storage_service.upload_file(
            file_data=BytesIO(file_contents), file_name=stored_name(uuid4(), filename),
        )
        file_response = await controller.create_file(
            FileCreate(name=filename, mimetype=file.content_type, file_path=file_url, document_language=document_language),
            current_user.email,
        )

        await _remember_hash(db_service, file_response.id, content_hash)
        version = await stamp_upload(db_service, file_response.id, filename, version_label, effective_date, document_key_override=document_key)
        file_response = await controller.get_file_by_id(file_response.id)
        await chatbot_queue.send_message({
            "action_type": "create",
            "file_id": file_response.id,
            "file_path": file_url,
            "name": filename,
            "mimetype": file.content_type,
            "user_id": current_user.email,
            "document_language": document_language.value,
            **version,
        })

        await record_audit(
            db_service, current_user.email, ACTION_FILE_UPLOAD, f"{file_response.id}:{filename}",
            detail={"bytes": len(file_contents), "sha256": content_hash, "version_no": version["version_no"]},
        )
        file_responses.append(file_response)
    return file_responses


@router.get(
    "/download-by-name",
    response_class=StreamingResponse,
    summary="Download a file by name",
    description="Downloads a file by its original name from the configured file store.",
)
async def download_file_by_name(
    current_user: CurrentUserDep,
    name: str = Query(..., description="Original file name"),
    path: str | None = Query(None, description="Stored blob path, if known — skips the database lookup"),
    db_service: DatabaseService = Depends(get_db_service),
    file_storage_service: FileStorageService = Depends(get_file_storage_service),
) -> StreamingResponse:
    stored_path = path
    mimetype = "application/octet-stream"
    if not stored_path:
        results = await db_service.call_procedure(StoredProcedures.FILTER_FILES, [None, name, None, True, 1, 1])
        rows = results[0] if results else []
        row = rows[0] if rows else None
        if not row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"File '{name}' not found.")
        stored_path = row.get("file_path")
        if not stored_path:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"File '{name}' has no stored path.")
        mimetype = row.get("mimetype") or mimetype
    blob_name = extract_blob_path_from_url(stored_path)
    try:
        file_stream = await file_storage_service.download_file(blob_name)
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"File '{name}' not found in storage.")
    return StreamingResponse(
        file_stream,
        media_type=mimetype,
        headers={"Content-Disposition": attachment_disposition(name)},
    )


@router.get(
    "/{file_id}/versions",
    summary="All versions of a file's document",
    description="Every upload of the document this file belongs to, newest first.",
    dependencies=[Depends(require_admin)],
)
async def get_file_versions(
    file_id: int,
    db_service: DatabaseService = Depends(get_db_service),
) -> list[dict]:
    record = await FileController(db_service).get_file_by_id(file_id)
    if not record.document_key:
        return []
    result = await db_service.call_procedure(StoredProcedures.LIST_DOCUMENT_VERSIONS, [record.document_key])
    return result[0] if result else []


@router.get(
    "/{file_id}",
    response_model=FileResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve a file record by ID",
    dependencies=[Depends(require_admin)],
)
async def get_file_by_id(
    file_id: int,
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
) -> FileResponse:
    return await FileController(db_service).get_file_by_id(file_id)


@router.get(
    "/{file_id}/status",
    response_model=FileStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Check a file's processing status",
    dependencies=[Depends(require_admin)],
)
async def get_file_status(
    file_id: int,
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
) -> FileStatusResponse:
    file_record = await FileController(db_service).get_file_by_id(file_id)
    return FileStatusResponse(
        id=file_record.id,
        processing_status=file_record.processing_status,
        processing_error=file_record.processing_error,
        vector_store_file_id=file_record.vector_store_file_id,
    )


@router.post(
    "/{file_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Re-parse and re-index a file",
    description="Drops existing vector chunks and queues a fresh parse-and-index pass.",
    dependencies=[Depends(require_admin)],
)
async def reindex_file(
    file_id: int,
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
    chatbot_queue: MessageQueueService = Depends(get_chatbot_queue),
) -> dict:
    record = await FileController(db_service).get_file_by_id(file_id)
    if not record.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"File {file_id} is not active and cannot be reindexed. Set its status to ACTIVE first.",
        )

    await FileController(db_service).update_processing_status(file_id, ProcessingStatus.PENDING)

    payload: dict = {
        "action_type": "create",
        "file_id": record.id,
        "file_path": record.file_path,
        "name": record.name,
        "mimetype": record.mimetype,
        "user_id": current_user.email,
        "document_language": (record.document_language or DocumentLanguage.EN).value,
    }
    if record.document_key:
        payload["document_key"] = record.document_key
        payload["version_no"] = record.version_number
        if record.version_label:
            payload["version_label"] = record.version_label

    await chatbot_queue.send_message(payload)
    await record_audit(
        db_service, current_user.email, ACTION_FILE_REINDEX, f"{file_id}:{record.name}",
        detail={"triggered_by": current_user.email},
    )
    return {"message": f"File {file_id} queued for reindexing.", "file_id": file_id}


@router.get(
    "/{file_id}/download",
    response_class=StreamingResponse,
    summary="Download a file by ID",
    dependencies=[Depends(require_admin)],
)
async def download_file(
    file_id: int,
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
    file_storage_service: FileStorageService = Depends(get_file_storage_service),
) -> StreamingResponse:
    file_record = await FileController(db_service).get_file_by_id(file_id)
    if not file_record.file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File {file_id} has no stored path.",
        )
    blob_name = extract_blob_path_from_url(file_record.file_path)
    try:
        file_stream = await file_storage_service.download_file(blob_name)
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"File {file_id} is no longer present in storage.",
        )
    return StreamingResponse(
        file_stream,
        media_type=file_record.mimetype,
        headers={"Content-Disposition": attachment_disposition(file_record.name)},
    )


@router.get(
    "/",
    response_model=list[FileResponse],
    status_code=status.HTTP_200_OK,
    summary="Retrieve all file records",
    dependencies=[Depends(require_admin)],
)
async def get_all_files(
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
) -> list[FileResponse]:
    return await FileController(db_service).get_all_files()


@router.delete(
    "/{file_id}",
    status_code=status.HTTP_200_OK,
    summary="Delete a file record",
    description="Accepts an integer SQL file ID or a KB document UUID.",
    dependencies=[Depends(require_admin)],
)
async def delete_file(
    file_id: str,
    current_user: CurrentUserDep,
    db_service: DatabaseService = Depends(get_db_service),
    settings: Settings = Depends(get_settings),
    file_storage_service: FileStorageService = Depends(get_file_storage_service),
    catalog=Depends(get_kb_catalog),
) -> JSONResponse:
    controller = FileController(db_service, file_storage_service)
    try:
        kind, identifier = classify_file_id(file_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"'{file_id}' is neither an integer file ID nor a knowledge-base UUID.",
        ) from exc
    extra: dict = {}
    if kind == "sql":
        result = await controller.delete_file(identifier, current_user.email)
        message = "File record deleted successfully"
        extra = {k: v for k, v in result.items() if k != "message"}
    elif (owning_file_id := await controller.find_file_id_by_vector_store_file_id(identifier)) is not None:
        result = await controller.delete_file(owning_file_id, current_user.email)
        message = f"Knowledge-base document {file_id} and its file record ({owning_file_id}) deleted successfully"
        extra = {k: v for k, v in result.items() if k != "message"}
    else:
        # No SQL record — try every language collection (active and disabled) so orphans are fully cleaned.
        orphan_chunks = 0
        for _lang in ("en", "ar", "mixed"):
            for _col in (collection_name_for(_lang, settings), disabled_collection_name_for(_lang, settings)):
                r = await kb_service.delete_document(settings, identifier, collection_name=_col)
                m = re.search(r"Deleted (\d+) chunk", r)
                if m:
                    orphan_chunks += int(m.group(1))
        message = f"Knowledge-base document {file_id} deleted successfully"
        extra = {"chunks_deleted": orphan_chunks}
    await record_audit(db_service, current_user.email, ACTION_FILE_DELETE, file_id, detail={"kind": kind})
    if catalog is not None:
        await catalog.refresh()
    return JSONResponse(content={"message": message, **extra}, status_code=status.HTTP_200_OK)


@router.patch(
    "/{file_id}/status",
    response_model=dict,
    summary="Update File Management Status (ACTIVE, DISABLE, INACTIVE)",
    description="Moves the file's chunks between active and disabled MongoDB collections.",
    dependencies=[Depends(require_admin)],
)
async def update_file_status(
    file_id: int,
    current_user: CurrentUserDep,
    status_state: FileLifecycleStatus = Query(..., description="File status: ACTIVE, DISABLE, or INACTIVE"),
    db_service: DatabaseService = Depends(get_db_service),
    search: SearchRuntime = Depends(get_search_runtime),
    settings: Settings = Depends(get_settings),
    catalog=Depends(get_kb_catalog),
) -> dict:
    is_active = status_state == FileLifecycleStatus.ACTIVE
    chunks_moved = 0
    mongo_note: str | None = None

    file_record = await FileController(db_service).get_file_by_id(file_id)
    vector_store_file_id = file_record.vector_store_file_id

    if not vector_store_file_id:
        mongo_note = "File has no vector_store_file_id — not yet indexed; no chunks moved."
        logger.warning("update_file_status: file %s has no vector_store_file_id; skipping MongoDB move.", file_id)
    else:
        # Scan ALL language collection pairs (en, ar, mixed) so chunks are found
        # even when the file's document_language in SQL differs from the collection
        # the chunks actually landed in during indexing.
        store = await search.store()
        lang_pairs = [
            (collection_name_for(_l, settings), disabled_collection_name_for(_l, settings))
            for _l in ("en", "ar", "mixed")
        ]
        for _active_col, _disabled_col in lang_pairs:
            _from = _disabled_col if is_active else _active_col
            _to = _active_col if is_active else _disabled_col
            n = await store.move_chunks_by_source_id(vector_store_file_id, _from, _to)
            chunks_moved += n
        if chunks_moved == 0:
            mongo_note = (
                f"No chunks found in any source collection for vector_store_file_id={vector_store_file_id}. "
                "They may already be in the target collection or the file was never indexed."
            )
            logger.warning(
                "update_file_status: 0 chunks moved for file %s (vsid=%s); searched all language pairs.",
                file_id, vector_store_file_id,
            )

    try:
        await db_service.call_procedure(
            StoredProcedures.UPDATE_FILE_STATUS,
            [file_id, is_active, current_user.email],
        )
    except Exception as e:
        # SQL update failed after MongoDB move succeeded — attempt to reverse all
        # moves so the two stores stay consistent, then surface the error.
        if vector_store_file_id and chunks_moved > 0:
            try:
                store = await search.store()
                for _active_col, _disabled_col in lang_pairs:
                    _from = _disabled_col if is_active else _active_col
                    _to = _active_col if is_active else _disabled_col
                    await store.move_chunks_by_source_id(vector_store_file_id, _to, _from)
            except Exception:
                logger.error(
                    "MongoDB/SQL divergence: chunks for file %s were moved but "
                    "SQL update failed and rollback also failed. Manual repair needed.",
                    file_id, exc_info=True,
                )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not update status for file {file_id} in database.",
        ) from e

    # Re-elect the latest version among the remaining active chunks so that
    # disabling the latest version promotes the previous one (is_latest=True),
    # and re-enabling a version restores its correct is_latest state.
    # No collection_name: sync_document stamps all language collections to handle
    # cases where chunks live in a different collection than document_language in SQL.
    if file_record.document_key:
        await sync_quietly(db_service, settings, file_record.document_key)

    if catalog is not None:
        await catalog.refresh()

    response = {
        "file_id": file_id,
        "status": status_state.value,
        "is_active": is_active,
        "chunks_moved": chunks_moved,
        "updated_by": current_user.email,
    }
    if mongo_note:
        response["mongo_note"] = mongo_note
    return response


@router.post(
    "/documents/{document_key}/generate-comparison",
    status_code=status.HTTP_200_OK,
    summary="Generate a prebaked comparison between the two most recent versions",
    dependencies=[Depends(require_admin)],
)
async def generate_document_comparison(
    document_key: str,
    force: bool = Query(False, description="Regenerate even if comparison chunks already exist."),
    db_service: DatabaseService = Depends(get_db_service),
    search: SearchRuntime = Depends(get_search_runtime),
    chat_llm: ChatLLM = Depends(get_chat_llm),
    settings: Settings = Depends(get_settings),
) -> dict:
    if not settings.COMPARISON_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Comparison generation is disabled (COMPARISON_ENABLED=False).",
        )
    try:
        return await generate_comparison(db_service, search, chat_llm, settings, document_key, force=force)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
