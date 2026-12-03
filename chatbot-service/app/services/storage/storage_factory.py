"""Chooses the file storage backend from STORAGE_TYPE.

One switch so swapping backends is a config change, not a code change.
Adding a backend means implementing FileStorageService and adding one branch.
"""
import logging

from app.config import Settings
from app.services.storage.storage_service import FileStorageService

logger = logging.getLogger(__name__)


def _require(settings: Settings, *names: str) -> list:
    """Return the named settings as plain strings, failing loudly if any are unset."""
    values, missing = [], []
    for name in names:
        value = getattr(settings, name, None)
        if value is None:
            missing.append(name)
            continue
        values.append(value.get_secret_value() if hasattr(value, "get_secret_value") else value)
    if missing:
        raise ValueError(
            f"STORAGE_TYPE={settings.STORAGE_TYPE!r} requires: {', '.join(missing)}."
        )
    return values


def _dir_mode(settings: Settings) -> int:
    """Parse LOCAL_STORAGE_DIR_MODE to an int (e.g. '770' → 0o770)."""
    return int(settings.LOCAL_STORAGE_DIR_MODE.strip(), 8)


def create_storage_service(settings: Settings) -> FileStorageService:
    """Build the configured storage backend. Call initialize() on the result."""
    storage_type = (settings.STORAGE_TYPE or "").lower()

    if storage_type == "local":
        from app.services.storage.local_file_storage import LocalFileStorage

        if not settings.LOCAL_STORAGE_PATH:
            raise ValueError("STORAGE_TYPE='local' requires LOCAL_STORAGE_PATH.")
        logger.info("File storage: local filesystem at %s", settings.LOCAL_STORAGE_PATH)
        return LocalFileStorage(
            root_path=settings.LOCAL_STORAGE_PATH,
            directory_mode=_dir_mode(settings),
            public_base_url=settings.LOCAL_STORAGE_PUBLIC_URL,
        )

    if storage_type == "azure":
        from app.services.storage.azure_blob_service import AzureBlobService

        account_url, account_name, account_key, container_name = _require(
            settings,
            "AZURE_STORAGE_ACCOUNT_URL",
            "AZURE_STORAGE_ACCOUNT_NAME",
            "AZURE_STORAGE_ACCOUNT_KEY",
            "AZURE_STORAGE_CONTAINER_NAME",
        )
        logger.info("File storage: Azure Blob Storage, container %s", container_name)
        return AzureBlobService(
            account_url=account_url,
            account_name=account_name,
            account_key=account_key,
            container_name=container_name,
            sas_expiry_minutes=int(settings.AZURE_STORAGE_SAS_EXPIRY_MINUTES),
        )

    raise ValueError(
        f"Unsupported STORAGE_TYPE: {settings.STORAGE_TYPE!r}. Expected: azure | local."
    )
