import logging
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from app.document_errors import StorageIntegrityError

CHUNK_SIZE = 256 * 1024
STAGING_DIRECTORY = ".staging"
logger = logging.getLogger(__name__)


def file_digest(stream: BinaryIO) -> tuple[int, str]:
    digest = sha256()
    size = 0
    while chunk := stream.read(CHUNK_SIZE):
        size += len(chunk)
        digest.update(chunk)
    return size, digest.hexdigest()


def storage_key(digest: str, extension: str) -> str:
    return f"{digest[:2]}/{digest}{extension}"


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class DocumentStorage:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def resolve_key(self, key: str) -> Path:
        relative = PurePosixPath(key)
        if (
            not relative.parts or relative.is_absolute() or relative.as_posix() != key or ".." in relative.parts
            or "\\" in key or ":" in key or "\x00" in key or relative.parts[0] == STAGING_DIRECTORY
        ):
            raise StorageIntegrityError("Invalid storage key")
        path = self.root.joinpath(*relative.parts)
        try:
            resolved = path.resolve()
        except RuntimeError:
            raise StorageIntegrityError("Storage key could not be resolved") from None
        if resolved != path:
            raise StorageIntegrityError("Storage key traverses a symbolic link or leaves the storage root")
        return path

    @contextmanager
    def staging_file(self) -> Iterator[tuple[Path, BinaryIO]]:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750)
        staging_dir = self.root / STAGING_DIRECTORY
        staging_dir.mkdir(exist_ok=True, mode=0o700)
        if staging_dir.is_symlink():
            raise StorageIntegrityError("Invalid staging directory")
        temp = NamedTemporaryFile(dir=staging_dir, prefix="upload-", suffix=".tmp", delete=False)
        path = Path(temp.name)
        try:
            yield path, temp
        finally:
            try:
                temp.close()
            finally:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('{"event":"storage_failure","code":"STAGING_CLEANUP_FAILED"}')

    def publish(self, source: Path, key: str, size: int, digest: str) -> None:
        with source.open("rb") as stream:
            os.fsync(stream.fileno())
        target = self.resolve_key(key)
        target.parent.mkdir(exist_ok=True, mode=0o750)
        try:
            os.link(source, target)
        except FileExistsError:
            # A previous rolled-back request may have left the same content in place.
            self.verify_file(key, size, digest)
        sync_directory(target.parent)
        sync_directory(self.root)

    def verify_file(self, key: str, size: int, digest: str) -> Path:
        path = self.resolve_key(key)
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise StorageIntegrityError("Stored path is not a regular file")
            if info.st_size != size:
                raise StorageIntegrityError("Stored file size does not match")
            with path.open("rb") as stream:
                actual_size, actual_digest = file_digest(stream)
        except FileNotFoundError:
            raise StorageIntegrityError("Stored file is missing") from None
        if actual_size != size or actual_digest != digest:
            raise StorageIntegrityError("Stored file size or SHA-256 does not match")
        return path
