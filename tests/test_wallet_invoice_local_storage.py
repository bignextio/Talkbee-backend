"""Private filesystem archive integration tests.

All archive data is synthetic and stored in isolated temporary
directories. Linux-specific security tests require native Linux.
"""

import os
import stat
import sys
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from app.services.wallet_invoice_local_storage import (
    LocalInvoiceStorage,
)

from app.services.wallet_invoice_storage_service import (
    ArchiveMetadata,
    InvalidPDF,
    MAX_PDF_BYTES,
    StorageConflict,
    StorageIntegrityError,
    StorageNotFound,
    StorageUnavailable,
    generate_object_key,
)


linux_only = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Private filesystem adapter requires Linux",
)

INVOICE_ID = UUID(
    "11111111-1111-4111-8111-111111111111"
)

DOCUMENT_ID = UUID(
    "22222222-2222-4222-8222-222222222222"
)

KEY = generate_object_key(
    INVOICE_ID,
    DOCUMENT_ID,
)

CONTENT = b"%PDF-1.7\nSynthetic archive\n%%EOF\n"

CHANGED = b"%PDF-1.7\nDifferent archive\n%%EOF\n"


def metadata(content=CONTENT, key=KEY):
    return ArchiveMetadata(
        key,
        sha256(content).hexdigest(),
        len(content),
    )


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / "private-archive"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


@pytest.fixture
def storage(root):
    return LocalInvoiceStorage(root)


def archive_file(root):
    return root / KEY


def prepare_parent(root):
    current = root

    for component in KEY.split("/")[:-1]:
        current = current / component
        current.mkdir(mode=0o700, exist_ok=True)
        current.chmod(0o700)

    return current


@pytest.mark.skipif(
    sys.platform == "linux",
    reason="Unsupported platform test",
)
def test_unsupported_platform(root):
    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(root)

    assert not list(root.iterdir())


@linux_only
def test_private_root_initialization(root):
    LocalInvoiceStorage(root)
    assert not list(root.iterdir())


@linux_only
def test_missing_root(tmp_path):
    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(
            tmp_path / "missing-root"
        )


@linux_only
@pytest.mark.parametrize("path", [
    Path("relative-root"),
    Path("/"),
    Path("/tmp/../tmp/archive"),
])
def test_invalid_root_path(path):
    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(path)


@linux_only
@pytest.mark.parametrize("mode", [
    0o755,
    0o770,
    0o777,
    0o750,
])
def test_insecure_root_permissions(root, mode):
    root.chmod(mode)

    try:
        with pytest.raises(StorageUnavailable):
            LocalInvoiceStorage(root)
    finally:
        root.chmod(0o700)


@linux_only
def test_root_is_regular_file(tmp_path):
    path = tmp_path / "archive-file"
    path.write_bytes(CONTENT)

    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(path)


@linux_only
def test_symlink_root(root, tmp_path):
    alias = tmp_path / "archive-alias"
    alias.symlink_to(root, target_is_directory=True)

    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(alias)


@linux_only
def test_symlink_root_ancestor(root, tmp_path):
    nested = root / "nested"
    nested.mkdir(mode=0o700)

    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)

    with pytest.raises(StorageUnavailable):
        LocalInvoiceStorage(alias / "nested")


@linux_only
def test_missing_archive_does_not_create_directories(
    root, storage
):
    with pytest.raises(StorageNotFound):
        storage.read_verified(metadata())

    assert not list(root.iterdir())


@linux_only
def test_archive_round_trip(root, storage):
    result = storage.put_if_absent(
        metadata(), CONTENT
    )

    assert result == metadata()
    assert storage.read_verified(result) == CONTENT
    assert archive_file(root).read_bytes() == CONTENT


@linux_only
def test_private_permissions(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    archive = archive_file(root)

    assert stat.S_IMODE(
        archive.stat().st_mode
    ) == 0o600

    assert archive.stat().st_uid == os.geteuid()

    current = archive.parent

    while current != root:
        assert stat.S_IMODE(
            current.stat().st_mode
        ) == 0o700

        assert current.stat().st_uid == os.geteuid()

        current = current.parent


@linux_only
def test_identical_duplicate(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    archive = archive_file(root)
    before = archive.stat()

    storage.put_if_absent(metadata(), CONTENT)

    after = archive.stat()

    assert before.st_ino == after.st_ino
    assert before.st_mtime_ns == after.st_mtime_ns
    assert archive.read_bytes() == CONTENT
    assert after.st_nlink == 1
    assert not list(root.rglob("*.tmp"))


@linux_only
def test_conflicting_duplicate(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    archive = archive_file(root)
    before = archive.stat()

    with pytest.raises(StorageConflict):
        storage.put_if_absent(
            metadata(CHANGED), CHANGED
        )

    after = archive.stat()

    assert before.st_ino == after.st_ino
    assert before.st_mtime_ns == after.st_mtime_ns
    assert archive.read_bytes() == CONTENT
    assert not list(root.rglob("*.tmp"))


@linux_only
def test_new_adapter_instance(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    restarted = LocalInvoiceStorage(root)

    assert restarted.read_verified(
        metadata()
    ) == CONTENT


@linux_only
def test_distinct_document_keys(root, storage):
    second_key = generate_object_key(
        INVOICE_ID, UUID(int=3)
    )

    second = metadata(CHANGED, second_key)

    storage.put_if_absent(metadata(), CONTENT)
    storage.put_if_absent(second, CHANGED)

    assert storage.read_verified(
        metadata()
    ) == CONTENT

    assert storage.read_verified(second) == CHANGED

    assert len(list(root.rglob("*.pdf"))) == 2


@linux_only
def test_invalid_content_creates_no_files(root, storage):
    with pytest.raises(InvalidPDF):
        storage.put_if_absent(
            metadata(b"invalid"),
            b"invalid",
        )

    assert not list(root.iterdir())


@linux_only
def test_wrong_checksum_creates_no_files(root, storage):
    wrong = ArchiveMetadata(
        KEY, "0" * 64, len(CONTENT)
    )

    with pytest.raises(StorageIntegrityError):
        storage.put_if_absent(wrong, CONTENT)

    assert not list(root.iterdir())


@linux_only
def test_wrong_size_creates_no_files(root, storage):
    wrong = ArchiveMetadata(
        KEY,
        sha256(CONTENT).hexdigest(),
        len(CONTENT) + 1,
    )

    with pytest.raises(StorageIntegrityError):
        storage.put_if_absent(wrong, CONTENT)

    assert not list(root.iterdir())


@linux_only
@pytest.mark.parametrize("value", [
    None,
    {},
    "invalid",
    True,
])
def test_invalid_metadata(root, storage, value):
    with pytest.raises(StorageIntegrityError):
        storage.put_if_absent(value, CONTENT)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(value)

    assert not list(root.iterdir())


@linux_only
def test_same_size_corruption(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    changed = CONTENT.replace(
        b"Synthetic", b"Corrupted"
    )

    assert len(changed) == len(CONTENT)

    archive_file(root).write_bytes(changed)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())


@linux_only
def test_truncated_archive(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    archive_file(root).write_bytes(CONTENT[:-1])

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())


@linux_only
def test_oversized_stored_archive(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    with archive_file(root).open("r+b") as file:
        file.truncate(MAX_PDF_BYTES + 1)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())


@linux_only
def test_maximum_archive_size(root, storage):
    prefix = b"%PDF-1.7\n"
    suffix = b"\n%%EOF"

    content = (
        prefix
        + b"x" * (
            MAX_PDF_BYTES
            - len(prefix)
            - len(suffix)
        )
        + suffix
    )

    assert len(content) == MAX_PDF_BYTES

    result = storage.put_if_absent(
        metadata(content), content
    )

    assert storage.read_verified(result) == content


@linux_only
@pytest.mark.parametrize("mode", [
    0o644,
    0o640,
    0o666,
    0o777,
])
def test_insecure_archive_permissions(
    root, storage, mode
):
    storage.put_if_absent(metadata(), CONTENT)

    archive_file(root).chmod(mode)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())


@linux_only
def test_insecure_nested_directory(root, storage):
    parent = prepare_parent(root)
    parent.chmod(0o755)

    try:
        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

        with pytest.raises(StorageUnavailable):
            storage.read_verified(metadata())

        assert not archive_file(root).exists()

    finally:
        parent.chmod(0o700)


@linux_only
@pytest.mark.parametrize("level", [0, 1, 2])
def test_symlink_directory_rejected(
    root, storage, tmp_path, level
):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)

    current = root
    parts = KEY.split("/")[:-1]

    for component in parts[:level]:
        current = current / component
        current.mkdir(mode=0o700)

    alias = current / parts[level]

    alias.symlink_to(
        outside, target_is_directory=True
    )

    with pytest.raises(StorageUnavailable):
        storage.put_if_absent(
            metadata(), CONTENT
        )

    with pytest.raises(StorageUnavailable):
        storage.read_verified(metadata())

    assert not list(outside.iterdir())
    assert alias.is_symlink()


@linux_only
def test_symlink_archive_rejected(
    root, storage, tmp_path
):
    prepare_parent(root)

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(CONTENT)
    outside.chmod(0o600)

    archive = archive_file(root)
    archive.symlink_to(outside)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())

    with pytest.raises(StorageConflict):
        storage.put_if_absent(
            metadata(), CONTENT
        )

    assert archive.is_symlink()
    assert outside.read_bytes() == CONTENT
    assert not list(root.rglob("*.tmp"))


@linux_only
def test_directory_at_archive_path(root, storage):
    prepare_parent(root)

    archive = archive_file(root)
    archive.mkdir(mode=0o700)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())

    with pytest.raises(StorageConflict):
        storage.put_if_absent(
            metadata(), CONTENT
        )

    assert archive.is_dir()


@linux_only
def test_named_pipe_at_archive_path(root, storage):
    prepare_parent(root)

    archive = archive_file(root)

    os.mkfifo(archive, mode=0o600)

    with pytest.raises(StorageIntegrityError):
        storage.read_verified(metadata())

    with pytest.raises(StorageConflict):
        storage.put_if_absent(
            metadata(), CONTENT
        )

    assert stat.S_ISFIFO(
        archive.lstat().st_mode
    )


@linux_only
def test_root_replaced_by_symlink(
    root, storage, tmp_path
):
    original = tmp_path / "original-root"
    root.rename(original)

    outside = tmp_path / "outside-root"
    outside.mkdir(mode=0o700)

    root.symlink_to(
        outside, target_is_directory=True
    )

    with pytest.raises(StorageUnavailable):
        storage.put_if_absent(
            metadata(), CONTENT
        )

    with pytest.raises(StorageUnavailable):
        storage.read_verified(metadata())

    assert not list(outside.iterdir())
    assert not list(original.iterdir())


@linux_only
def test_missing_final_file(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    archive_file(root).unlink()

    with pytest.raises(StorageNotFound):
        storage.read_verified(metadata())


@linux_only
def test_no_temporary_files_after_success(root, storage):
    storage.put_if_absent(metadata(), CONTENT)

    files = [
        path for path in root.rglob("*")
        if path.is_file()
    ]

    assert files == [archive_file(root)]
    assert files[0].stat().st_nlink == 1


# Concurrent publication and failure recovery tests.

@linux_only
@pytest.mark.parametrize("writers", [2, 4, 8])
def test_concurrent_identical_writers(root, writers):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(writers)

    def write():
        adapter = LocalInvoiceStorage(root)

        barrier.wait(timeout=10)

        return adapter.put_if_absent(
            metadata(), CONTENT
        )

    with ThreadPoolExecutor(
        max_workers=writers
    ) as executor:

        futures = [
            executor.submit(write)
            for _ in range(writers)
        ]

        results = [
            future.result(timeout=20)
            for future in futures
        ]

    assert results == [metadata()] * writers

    adapter = LocalInvoiceStorage(root)

    assert adapter.read_verified(
        metadata()
    ) == CONTENT

    assert len(list(root.rglob("*.pdf"))) == 1

    assert archive_file(root).stat().st_nlink == 1

    assert not list(root.rglob("*.tmp"))


@linux_only
@pytest.mark.parametrize("writers", [2, 4, 8])
def test_concurrent_conflicting_writers(root, writers):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(writers)

    def write(index):
        adapter = LocalInvoiceStorage(root)

        content = (
            b"%PDF-1.7\n"
            + f"Writer {index}".encode("ascii")
            + b"\n%%EOF\n"
        )

        expected = metadata(content)

        barrier.wait(timeout=10)

        try:
            adapter.put_if_absent(
                expected, content
            )

        except StorageConflict:
            return ("conflict", expected, content)

        return ("success", expected, content)

    with ThreadPoolExecutor(
        max_workers=writers
    ) as executor:

        futures = [
            executor.submit(write, index)
            for index in range(writers)
        ]

        results = [
            future.result(timeout=20)
            for future in futures
        ]

    successful = [
        result for result in results
        if result[0] == "success"
    ]

    conflicts = [
        result for result in results
        if result[0] == "conflict"
    ]

    assert len(successful) == 1

    assert len(conflicts) == writers - 1

    _, expected, content = successful[0]

    adapter = LocalInvoiceStorage(root)

    assert adapter.read_verified(
        expected
    ) == content

    assert archive_file(root).read_bytes() == content

    assert len(list(root.rglob("*.pdf"))) == 1

    assert archive_file(root).stat().st_nlink == 1

    assert not list(root.rglob("*.tmp"))


@linux_only
def test_concurrent_distinct_documents(root):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    writers = 4
    barrier = Barrier(writers)

    def write(index):
        key = generate_object_key(
            INVOICE_ID,
            UUID(int=index + 100),
        )

        content = (
            b"%PDF-1.7\n"
            + f"Document {index}".encode("ascii")
            + b"\n%%EOF\n"
        )

        expected = metadata(content, key)

        adapter = LocalInvoiceStorage(root)

        barrier.wait(timeout=10)

        adapter.put_if_absent(expected, content)

        return expected, content

    with ThreadPoolExecutor(
        max_workers=writers
    ) as executor:

        futures = [
            executor.submit(write, index)
            for index in range(writers)
        ]

        results = [
            future.result(timeout=20)
            for future in futures
        ]

    adapter = LocalInvoiceStorage(root)

    for expected, content in results:
        assert adapter.read_verified(
            expected
        ) == content

    assert len(list(root.rglob("*.pdf"))) == writers

    assert not list(root.rglob("*.tmp"))


@linux_only
def test_file_fsync_failure_before_publication(
    root, storage, monkeypatch
):
    import errno

    original_fsync = os.fsync
    failures = []

    def failing_fsync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            failures.append(True)

            raise OSError(
                errno.EIO,
                "Synthetic file fsync failure",
            )

        return original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "fsync", failing_fsync
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    assert len(failures) == 1

    assert not archive_file(root).exists()

    assert not list(root.rglob("*.tmp"))

    with pytest.raises(StorageNotFound):
        storage.read_verified(metadata())

    assert storage.put_if_absent(
        metadata(), CONTENT
    ) == metadata()

    assert storage.read_verified(
        metadata()
    ) == CONTENT


@linux_only
def test_publication_failure_before_link(
    root, storage, monkeypatch
):
    import errno

    failures = []

    def failing_link(*args, **kwargs):
        failures.append(True)

        raise OSError(
            errno.EIO,
            "Synthetic publication failure",
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "link", failing_link
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    assert len(failures) == 1

    assert not archive_file(root).exists()

    assert not list(root.rglob("*.tmp"))

    assert storage.put_if_absent(
        metadata(), CONTENT
    ) == metadata()

    assert storage.read_verified(
        metadata()
    ) == CONTENT


@linux_only
def test_uncertain_publication_after_link(
    root, storage, monkeypatch
):
    import errno

    original_link = os.link
    publications = []

    def publish_then_fail(*args, **kwargs):
        original_link(*args, **kwargs)

        publications.append(True)

        raise OSError(
            errno.EIO,
            "Synthetic uncertain publication",
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "link", publish_then_fail
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    assert len(publications) == 1

    archive = archive_file(root)

    assert archive.read_bytes() == CONTENT

    before = archive.stat()

    assert not list(root.rglob("*.tmp"))

    restarted = LocalInvoiceStorage(root)

    assert restarted.read_verified(
        metadata()
    ) == CONTENT

    assert restarted.put_if_absent(
        metadata(), CONTENT
    ) == metadata()

    after = archive.stat()

    assert before.st_ino == after.st_ino

    assert before.st_mtime_ns == after.st_mtime_ns

    assert after.st_nlink == 1


@linux_only
def test_uncertain_publication_conflicting_retry(
    root, storage, monkeypatch
):
    import errno

    original_link = os.link

    def publish_then_fail(*args, **kwargs):
        original_link(*args, **kwargs)

        raise OSError(
            errno.EIO,
            "Synthetic uncertain publication",
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "link", publish_then_fail
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    restarted = LocalInvoiceStorage(root)

    with pytest.raises(StorageConflict):
        restarted.put_if_absent(
            metadata(CHANGED), CHANGED
        )

    assert restarted.read_verified(
        metadata()
    ) == CONTENT

    assert archive_file(root).read_bytes() == CONTENT

    assert not list(root.rglob("*.tmp"))


@linux_only
def test_directory_fsync_failure_after_publication(
    root, storage, monkeypatch
):
    import errno

    original_fsync = os.fsync
    failures = []

    def fail_once_after_publication(fd):
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and archive_file(root).exists()
            and not failures
        ):
            failures.append(True)

            raise OSError(
                errno.EIO,
                "Synthetic directory fsync failure",
            )

        return original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "fsync",
            fail_once_after_publication,
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    assert len(failures) == 1

    assert archive_file(root).read_bytes() == CONTENT

    assert not list(root.rglob("*.tmp"))

    restarted = LocalInvoiceStorage(root)

    archive = archive_file(root)
    before = archive.stat()

    parent = archive.parent.stat()
    parent_identity = (parent.st_dev, parent.st_ino)

    successful_directory_syncs = []

    def observe_retry_fsync(fd):
        info = os.fstat(fd)

        result = original_fsync(fd)

        if stat.S_ISDIR(info.st_mode):
            successful_directory_syncs.append(
                (info.st_dev, info.st_ino)
            )

        return result

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "fsync", observe_retry_fsync
        )

        assert restarted.put_if_absent(
            metadata(), CONTENT
        ) == metadata()

    assert parent_identity in successful_directory_syncs

    after = archive.stat()

    assert before.st_ino == after.st_ino
    assert before.st_mtime_ns == after.st_mtime_ns
    assert archive.read_bytes() == CONTENT
    assert not list(root.rglob("*.tmp"))

    assert restarted.read_verified(
        metadata()
    ) == CONTENT


@linux_only
def test_cleanup_failure_leaves_recoverable_archive(
    root, storage, monkeypatch
):
    import errno

    original_unlink = os.unlink
    failures = []

    def failing_unlink(name, *args, **kwargs):
        if (
            str(name).startswith(".invoice-")
            and str(name).endswith(".tmp")
        ):
            failures.append(True)

            raise OSError(
                errno.EIO,
                "Synthetic temporary cleanup failure",
            )

        return original_unlink(
            name, *args, **kwargs
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            os, "unlink", failing_unlink
        )

        with pytest.raises(StorageUnavailable):
            storage.put_if_absent(
                metadata(), CONTENT
            )

    assert len(failures) == 1

    archive = archive_file(root)

    assert archive.read_bytes() == CONTENT

    leftovers = list(root.rglob("*.tmp"))

    assert len(leftovers) == 1

    assert leftovers[0].stat().st_ino == (
        archive.stat().st_ino
    )

    assert archive.stat().st_nlink == 2

    restarted = LocalInvoiceStorage(root)

    assert restarted.read_verified(
        metadata()
    ) == CONTENT

    assert restarted.put_if_absent(
        metadata(), CONTENT
    ) == metadata()

    # A retry must not silently delete an older
    # temporary file that could belong to another writer.
    assert list(root.rglob("*.tmp")) == leftovers

    # Explicit cleanup is safe here because the isolated
    # test owns the directory and all writers have stopped.
    leftovers[0].unlink()

    assert archive.stat().st_nlink == 1

    assert restarted.read_verified(
        metadata()
    ) == CONTENT

