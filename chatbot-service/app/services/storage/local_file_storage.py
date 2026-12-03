"""Filesystem-backed file storage for an OpenShift persistent volume.

Point LOCAL_STORAGE_PATH at a mounted PVC and set STORAGE_TYPE=local.

Two deployment constraints, both load-bearing:
* The ingestion and chat paths must mount the **same** volume, because only
  paths cross the boundary between them — one writes the upload, the other
  reads it. On OpenShift that means a **ReadWriteMany** PVC, not RWO.
* Pods run under an arbitrary UID that is always a member of group 0. The
  volume must be group-writable (fsGroup in the pod security context). This
  class creates directories with LOCAL_STORAGE_DIR_MODE (default 770) and
  applies it explicitly with chmod so the process umask cannot narrow it.
"""
import asyncio
import logging
import os
import shutil
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlsplit

from app.services.storage.storage_service import FileStorageService

logger = logging.getLogger(__name__)


class LocalFileStorage(FileStorageService):
    """Stores files as a directory tree under a single root."""

    def __init__(
        self,
        root_path: str,
        directory_mode: int = 0o770,
        public_base_url: str | None = None,
    ):
        """
        :param root_path: Directory the store lives in; created if absent.
        :param directory_mode: Octal permission bits for created directories.
            Group-writable by default so two pods with different UIDs (sharing
            group 0) can both write to the PVC. Pass int(mode_string, 8).
        :param public_base_url: Optional base URL serving root_path over HTTP.
            When set, get_download_url() returns a full URL; without it the
            method returns None and callers degrade gracefully.
        """
        if not root_path:
            raise ValueError("root_path must be a non-empty string.")
        self._root = Path(root_path).resolve()
        self._directory_mode = directory_mode
        self._public_base_url = public_base_url.rstrip("/") if public_base_url else None

    async def initialize(self):
        await asyncio.to_thread(self._root.mkdir, parents=True, exist_ok=True)
        if not os.access(self._root, os.W_OK):
            raise RuntimeError(
                f"LOCAL_STORAGE_PATH '{self._root}' is not writable by this process "
                f"(uid={os.getuid()}, gid={os.getgid()}). "
                f"On OpenShift the volume needs to be group-writable — set fsGroup on the pod."
            )
        logger.info("LocalFileStorage ready at %s", self._root)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve(self, file_reference: str) -> Path:
        """Maps a store-relative path (or an old Azure URL) onto disk.

        Refuses anything that escapes the root. Paths come from user-supplied
        filenames and old Azure blob URLs, so traversal must be blocked here.
        """
        reference = (file_reference or "").strip()
        if not reference:
            raise ValueError("file_name must not be empty.")
        parsed = urlsplit(reference)
        if parsed.scheme in ("http", "https"):
            reference = parsed.path
        reference = reference.replace("\\", "/").lstrip("/")
        candidate = (self._root / reference).resolve()
        if candidate != self._root and self._root not in candidate.parents:
            raise ValueError(f"Refusing to access a path outside the store: {file_reference!r}")
        return candidate

    def _make_directories(self, directory: Path) -> None:
        """Create ``directory`` and each missing parent with the configured mode.

        Path.mkdir(parents=True, mode=X) applies mode only to the last
        component, and even that is masked by umask. This walks up to find
        what is missing, then creates and chmod's each level in order, so
        every new directory is reliably group-writable regardless of umask.
        """
        missing: list[Path] = []
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        for level in reversed(missing):
            try:
                level.mkdir(mode=self._directory_mode)
            except FileExistsError:
                continue
            level.chmod(self._directory_mode)

    def _write(self, target: Path, data: bytes) -> None:
        self._make_directories(target.parent)
        # Write to a staging file then rename atomically, so a concurrent
        # reader on the other pod never sees a half-written file.
        staging = target.with_name(f".{target.name}.partial")
        staging.write_bytes(data)
        os.replace(staging, target)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def upload_file(self, file_data: BytesIO, file_name: str) -> str:
        """Writes the file and returns the store-relative path."""
        target = self._resolve(file_name)
        file_data.seek(0)
        payload = file_data.read()
        await asyncio.to_thread(self._write, target, payload)
        relative = target.relative_to(self._root).as_posix()
        logger.info("Stored %s (%d bytes)", relative, len(payload))
        return relative

    async def download_file(self, file_name: str) -> BytesIO:
        """Reads the file into an in-memory buffer."""
        target = self._resolve(file_name)
        try:
            return BytesIO(await asyncio.to_thread(target.read_bytes))
        except (FileNotFoundError, IsADirectoryError):
            raise FileNotFoundError(f"File not found: {file_name}") from None

    async def delete_file(self, file_name: str) -> bool:
        """Removes the file. Missing is treated as success."""
        target = self._resolve(file_name)
        try:
            await asyncio.to_thread(target.unlink)
        except FileNotFoundError:
            pass
        except IsADirectoryError:
            await asyncio.to_thread(shutil.rmtree, target, True)
        return True

    async def exists(self, file_name: str) -> bool:
        try:
            target = self._resolve(file_name)
        except ValueError:
            return False
        return await asyncio.to_thread(target.is_file)

    def get_download_url(self, file_name: str) -> str | None:
        """A direct HTTP URL for the file, only when a static server is configured."""
        if not self._public_base_url:
            return None
        try:
            relative = self._resolve(file_name).relative_to(self._root).as_posix()
        except ValueError:
            return None
        return f"{self._public_base_url}/{quote(relative)}"
