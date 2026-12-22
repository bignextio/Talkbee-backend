"""Linux-only private filesystem invoice archive adapter.

Intended for isolated development and integration tests.

The caller must provision a trusted private root directory owned
by the effective service user. This adapter is not an authorization
boundary and does not protect against privileged or same-UID actors.
"""

import errno
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.services.wallet_invoice_storage_service import (
    ArchiveMetadata,
    InvalidPDF,
    MAX_PDF_BYTES,
    StorageConflict,
    StorageIntegrityError,
    StorageNotFound,
    StorageUnavailable,
    validate_object_key,
    validate_pdf,
)


class LocalInvoiceStorage:
    """Private, conditional-create filesystem storage."""

    def __init__(self, root: Path) -> None:
        if sys.platform != "linux":
            raise StorageUnavailable(
                "Private filesystem storage requires Linux"
            )

        required_flags = (
            "O_NOFOLLOW",
            "O_DIRECTORY",
            "O_NONBLOCK",
            "O_EXCL",
        )

        if not all(
            hasattr(os, name) for name in required_flags
        ):
            raise StorageUnavailable(
                "Required filesystem protections unavailable"
            )

        required_functions = (
            os.open,
            os.mkdir,
            os.link,
            os.unlink,
        )

        if not all(
            function in os.supports_dir_fd
            for function in required_functions
        ):
            raise StorageUnavailable(
                "Directory-relative operations unavailable"
            )

        root = Path(root)

        if (
            not root.is_absolute()
            or ".." in root.parts
            or root == Path("/")
        ):
            raise StorageUnavailable(
                "Invalid private archive root"
            )

        self._root = root

        with self._open_root():
            pass

    @staticmethod
    def _directory_flags() -> int:
        return (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
        )

    @staticmethod
    def _check_directory(fd: int) -> None:
        info = os.fstat(fd)

        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise StorageUnavailable(
                "Archive directory is not private"
            )

    @contextmanager
    def _open_root(self):
        fd = None

        try:
            fd = os.open(
                "/",
                self._directory_flags(),
            )

            for component in self._root.parts[1:]:
                child = os.open(
                    component,
                    self._directory_flags(),
                    dir_fd=fd,
                )

                os.close(fd)
                fd = child

            self._check_directory(fd)

            yield fd

        except OSError:
            raise StorageUnavailable(
                "Private archive root unavailable"
            ) from None

        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def _object_directory(
        self,
        object_key: str,
        *,
        create: bool,
    ):
        parts = validate_object_key(object_key).split("/")

        with self._open_root() as root_fd:
            current = root_fd
            opened = []

            try:
                for component in parts[:-1]:
                    if create:
                        try:
                            os.mkdir(
                                component,
                                mode=0o700,
                                dir_fd=current,
                            )
                        except FileExistsError:
                            pass

                    child = os.open(
                        component,
                        self._directory_flags(),
                        dir_fd=current,
                    )

                    opened.append(child)

                    self._check_directory(child)

                    if create:
                        os.fsync(child)
                        os.fsync(current)

                    current = child

                yield current, parts[-1]

            except FileNotFoundError:
                if create:
                    raise StorageUnavailable(
                        "Archive directory unavailable"
                    ) from None

                raise StorageNotFound(
                    "Invoice archive not found"
                ) from None

            except OSError:
                raise StorageUnavailable(
                    "Archive directory operation failed"
                ) from None

            finally:
                for fd in reversed(opened):
                    os.close(fd)

    @staticmethod
    def _validate_metadata(
        metadata: ArchiveMetadata,
    ) -> None:
        if type(metadata) is not ArchiveMetadata:
            raise StorageIntegrityError(
                "Invalid archive metadata"
            )

        metadata.__post_init__()

    @staticmethod
    def _read_at(
        directory_fd: int,
        filename: str,
        metadata: ArchiveMetadata,
    ) -> bytes:
        fd = None

        try:
            fd = os.open(
                filename,
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )

            info = os.fstat(fd)

            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise StorageIntegrityError(
                    "Invalid private archive file"
                )

            if not 1 <= info.st_size <= MAX_PDF_BYTES:
                raise StorageIntegrityError(
                    "Invalid stored archive size"
                )

            if info.st_size != metadata.size_bytes:
                raise StorageIntegrityError(
                    "Stored archive size mismatch"
                )

            with os.fdopen(fd, "rb") as file:
                fd = None

                content = file.read(
                    MAX_PDF_BYTES + 1
                )

            validate_pdf(
                content,
                expected_sha256=metadata.sha256,
                expected_size=metadata.size_bytes,
            )

            return content

        except FileNotFoundError:
            raise StorageNotFound(
                "Invoice archive not found"
            ) from None

        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StorageIntegrityError(
                    "Unsafe archive file"
                ) from None

            raise StorageUnavailable(
                "Invoice archive read failed"
            ) from None

        finally:
            if fd is not None:
                os.close(fd)

    def read_verified(
        self,
        metadata: ArchiveMetadata,
    ) -> bytes:
        self._validate_metadata(metadata)

        with self._object_directory(
            metadata.object_key,
            create=False,
        ) as (directory_fd, filename):
            return self._read_at(
                directory_fd,
                filename,
                metadata,
            )

    def put_if_absent(
        self,
        metadata: ArchiveMetadata,
        content: bytes,
    ) -> ArchiveMetadata:
        self._validate_metadata(metadata)

        validate_pdf(
            content,
            expected_sha256=metadata.sha256,
            expected_size=metadata.size_bytes,
        )

        with self._object_directory(
            metadata.object_key,
            create=True,
        ) as (directory_fd, filename):

            temporary = (
                f".invoice-{uuid4().hex}.tmp"
            )

            temporary_created = False
            fd = None

            try:
                fd = os.open(
                    temporary,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )

                temporary_created = True

                os.fchmod(fd, 0o600)

                with os.fdopen(fd, "wb") as file:
                    fd = None

                    written = file.write(content)

                    if written != len(content):
                        raise StorageUnavailable(
                            "Incomplete invoice archive write"
                        )

                    file.flush()
                    os.fsync(file.fileno())

                try:
                    os.link(
                        temporary,
                        filename,
                        src_dir_fd=directory_fd,
                        dst_dir_fd=directory_fd,
                        follow_symlinks=False,
                    )

                except FileExistsError:
                    try:
                        existing = self._read_at(
                            directory_fd,
                            filename,
                            metadata,
                        )

                    except (
                        StorageIntegrityError,
                        InvalidPDF,
                    ):
                        raise StorageConflict(
                            "Existing invoice archive conflicts"
                        ) from None

                    if existing != content:
                        raise StorageConflict(
                            "Existing invoice archive conflicts"
                        )

                os.fsync(directory_fd)

                persisted = self._read_at(
                    directory_fd,
                    filename,
                    metadata,
                )

                if persisted != content:
                    raise StorageIntegrityError(
                        "Persisted invoice archive mismatch"
                    )

            except OSError:
                raise StorageUnavailable(
                    "Invoice archive write failed"
                ) from None

            finally:
                if fd is not None:
                    os.close(fd)

                if temporary_created:
                    try:
                        os.unlink(
                            temporary,
                            dir_fd=directory_fd,
                        )

                        os.fsync(directory_fd)

                    except OSError:
                        raise StorageUnavailable(
                            "Archive cleanup outcome uncertain"
                        ) from None

            return metadata
