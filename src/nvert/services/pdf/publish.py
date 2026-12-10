import errno
import hashlib
import os
import secrets
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from io import BufferedIOBase
from pathlib import Path
from typing import BinaryIO, Final, Literal, final

from nvert.services.pdf.errors import InspectionError, PublicationError, RejectionCode
from nvert.services.pdf.inspect import inspect_bytes, open_regular_input, read_bounded_input
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.types import (
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    VerificationReport,
)
from nvert.services.pdf.verify import verify_comment_candidate, verify_content_batch_candidate
from nvert.services.pdf.verify_transform import _verify_transform_with_inventory
from nvert.services.pdf.writer import (
    _append_content_batch_revision,
    append_comment_revision,
    append_content_batch_revision,
)


@dataclass(frozen=True, slots=True)
class PublicationOptions:
    """Select destination handling and resource limits for one publication."""

    overwrite: bool = False
    policy: InspectionPolicy = field(default_factory=InspectionPolicy)


@dataclass(frozen=True, slots=True)
class PublicationResult:
    """Record the hashes and location of a verified published output."""

    destination: Path
    input_sha256: str
    output_sha256: str
    unchanged: bool


def _check_destination(
    source: Path, destination: Path, overwrite: bool, source_state: os.stat_result
) -> None:
    if source.resolve() == destination.resolve():
        raise PublicationError(RejectionCode.OUTPUT_COLLISION, "output resolves to input")
    with suppress(FileNotFoundError, NotADirectoryError):
        if os.path.samestat(source_state, destination.stat()):
            raise PublicationError(RejectionCode.OUTPUT_COLLISION, "output is a hardlink to input")
    # lexists also reports a dangling symlink, which os.link would refuse to replace.
    if os.path.lexists(destination) and not overwrite:
        raise PublicationError(RejectionCode.OUTPUT_EXISTS, "output already exists")


# The process umask applies, as for any newly created file.
_OUTPUT_MODE: Final[int] = 0o666
_WINDOWS: Final[bool] = os.name == "nt"
_SNAPSHOT_BLOCK_SIZE: Final[int] = 1024**2
_LOCK_PREFIX: Final[str] = ".nvert-lock-"
# Filesystems that cannot sync a directory report one of these after the link already exists.
_UNSUPPORTED_DIRECTORY_SYNC: Final[frozenset[int]] = frozenset(
    {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)


def _sync_directory(directory_fd: int, destination: Path) -> None:
    try:
        os.fsync(directory_fd)
    except OSError as error:
        if error.errno not in _UNSUPPORTED_DIRECTORY_SYNC:
            raise PublicationError(
                RejectionCode.OUTPUT_IO,
                f"output published at {destination}; directory sync failed "
                f"and durability is unconfirmed: {error}",
                published_path=destination,
            ) from error


def _published_identity(state: os.stat_result) -> tuple[int, int, int, int]:
    # Linking and unlinking the staging name change ctime.
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


@final
@dataclass(frozen=True, slots=True)
class _PublicationDirectory:
    path: Path
    initial: os.stat_result
    fd: int | None

    @classmethod
    def open(cls, parent: Path) -> _PublicationDirectory:
        if _WINDOWS:
            path = parent.resolve(strict=True)
            return cls(path, path.stat(), None)
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return cls(parent, os.fstat(fd), fd)
        except BaseException:
            os.close(fd)
            raise

    def name(self, name: str) -> str | Path:
        return self.path / name if self.fd is None else name

    def check(self, parent: Path, initial: os.stat_result) -> None:
        try:
            original = self.path.stat() if self.fd is None else os.fstat(self.fd)
            current = parent.stat()
        except OSError as error:
            raise PublicationError(
                RejectionCode.OUTPUT_CHANGED, "output directory changed"
            ) from error
        identities = {(state.st_dev, state.st_ino) for state in (initial, original, current)}
        if len(identities) != 1:
            raise PublicationError(RejectionCode.OUTPUT_CHANGED, "output directory changed")

    def replace(self, source: str, destination: str) -> None:
        os.replace(
            self.name(source), self.name(destination), src_dir_fd=self.fd, dst_dir_fd=self.fd
        )

    def publish_new(self, source: str, destination: str) -> None:
        try:
            if self.fd is None:
                os.rename(self.name(source), self.name(destination))
            else:
                os.link(source, destination, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except FileExistsError as error:
            # Another process created the destination after the final check.
            raise PublicationError(RejectionCode.OUTPUT_EXISTS, "output already exists") from error

    def discard(self, name: str) -> bool:
        if self.fd is None:
            try:
                self.check(self.path, self.initial)
            except PublicationError:
                return False
        with suppress(FileNotFoundError):
            os.unlink(self.name(name), dir_fd=self.fd)
        return True

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)


@final
@dataclass(slots=True)
class _PublicationEntry:
    path: Path
    track_rollback: bool = False
    directory: _PublicationDirectory | None = None
    backup: str | None = None
    published: tuple[int, int, int, int] | None = None
    locked_parent: os.stat_result | None = None

    def lock_path(self) -> Path:
        # Normalize the entry name without following a symlink at the destination.
        name = os.path.normcase(self.path.name)
        if os.name == "nt":
            name = name.rstrip(" .")
        elif sys.platform == "darwin":
            name = unicodedata.normalize("NFD", name).casefold()
        if name.startswith(_LOCK_PREFIX):
            raise PublicationError(RejectionCode.OUTPUT_COLLISION, "output name reserved for locks")
        key = hashlib.sha256(os.fsencode(name)).hexdigest()
        try:
            return self.path.parent.resolve(strict=True) / f"{_LOCK_PREFIX}{key}.sqlite3"
        except OSError as error:
            raise PublicationError(
                RejectionCode.OUTPUT_IO, f"cannot resolve publication lock directory: {error}"
            ) from error

    def ensure_lock(self, cleanup: ExitStack) -> os.stat_result:
        if self.locked_parent is None:
            self.locked_parent = _acquire_publication_lock(cleanup, self.lock_path(), self.path)
        return self.locked_parent

    def prepare(self, directory: _PublicationDirectory, *, overwrite: bool) -> None:
        self.directory = (
            directory if directory.fd is None else replace(directory, fd=os.dup(directory.fd))
        )
        if not overwrite:
            return
        for _ in range(10):
            backup = f".nvert-{secrets.token_hex(16)}.bak"
            try:
                source = directory.name(self.path.name)
                target = directory.name(backup)
                if directory.fd is None:
                    state = os.lstat(source)
                    if stat.S_ISLNK(state.st_mode):
                        os.symlink(
                            os.readlink(source),
                            target,
                            target_is_directory=bool(
                                getattr(state, "st_file_attributes", 0)
                                & stat.FILE_ATTRIBUTE_DIRECTORY
                            ),
                        )
                    else:
                        os.link(source, target)
                else:
                    os.link(
                        source,
                        target,
                        src_dir_fd=directory.fd,
                        dst_dir_fd=directory.fd,
                        follow_symlinks=False,
                    )
            except FileNotFoundError:
                return
            except FileExistsError:
                continue
            except OSError as error:
                raise PublicationError(
                    RejectionCode.OUTPUT_IO, f"cannot back up existing output at {self.path}"
                ) from error
            self.backup = backup
            return
        raise PublicationError(RejectionCode.OUTPUT_IO, "cannot allocate output backup")

    def remove_linked_temporary(self, temporary: str, directory_fd: int) -> None:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except OSError as error:
            if self.track_rollback:
                raise
            raise PublicationError(
                RejectionCode.OUTPUT_IO,
                f"output published at {self.path}; temporary name cleanup failed "
                f"and durability is unconfirmed: {error}",
                published_path=self.path,
            ) from error

    def rollback(self) -> str | None:
        if self.published is None or self.directory is None:
            return None
        directory = self.directory
        published_name = directory.name(self.path.name)
        try:
            current = os.stat(published_name, dir_fd=directory.fd, follow_symlinks=False)
            if _published_identity(current) != self.published:
                raise PublicationError(RejectionCode.OUTPUT_CHANGED, "published entry changed")
            directory.check(self.path.parent, directory.initial)
            if self.backup is None:
                os.unlink(published_name, dir_fd=directory.fd)
            else:
                directory.replace(self.backup, self.path.name)
                self.backup = None
        except (OSError, PublicationError) as error:
            message = f"cannot roll back {self.path}: {error}"
            if self.backup is not None:
                backup_path = directory.path / self.backup
                message += f". Backup retained in the original directory at {backup_path}"
                self.backup = None
            return message
        return None

    def discard_backup(self) -> Path | None:
        directory = self.directory
        backup = self.backup
        if directory is None or backup is None:
            return None
        try:
            if directory.discard(backup):
                self.backup = None
                return None
        except OSError:
            pass
        return directory.path / backup

    def close(self) -> None:
        if self.directory is not None:
            self.directory.close()


def _lock_publications(cleanup: ExitStack, *entries: _PublicationEntry) -> None:
    locks = sorted(((entry.lock_path(), entry) for entry in entries), key=lambda lock: lock[0])
    for path, entry in locks:
        entry.locked_parent = _acquire_publication_lock(cleanup, path, entry.path)


def _acquire_publication_lock(cleanup: ExitStack, path: Path, destination: Path) -> os.stat_result:
    try:
        parent = path.parent.stat()
        connection = sqlite3.connect(path, timeout=0)
        cleanup.callback(connection.close)
        connection.execute("BEGIN IMMEDIATE")
    except (OSError, sqlite3.Error) as error:
        if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise PublicationError(
                RejectionCode.OUTPUT_CHANGED, f"publication in progress at {destination}"
            ) from error
        raise PublicationError(
            RejectionCode.OUTPUT_IO, f"cannot acquire publication lock for {destination}: {error}"
        ) from error
    return parent


def _allocate_temporary(directory: _PublicationDirectory) -> tuple[str, int]:
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _ in range(10):
        name = f".nvert-{secrets.token_hex(16)}.tmp"
        try:
            descriptor = os.open(directory.name(name), flags, _OUTPUT_MODE, dir_fd=directory.fd)
        except FileExistsError:
            continue
        return name, descriptor
    raise PublicationError(RejectionCode.OUTPUT_IO, "cannot allocate temporary output")


def _stage_bytes(descriptor: int, candidate: bytes) -> os.stat_result:
    with os.fdopen(descriptor, "w+b") as stream:
        expected_sha256 = hashlib.sha256(candidate).digest()
        stream.write(candidate)
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        if hashlib.file_digest(stream, "sha256").digest() != expected_sha256:
            raise PublicationError(
                RejectionCode.PRESERVATION_CHECK_FAILED,
                "temporary output differs from verified candidate",
            )
        return os.fstat(stream.fileno())


def _publish_bytes(
    entry: _PublicationEntry,
    candidate: bytes,
    overwrite: bool,
    initial_parent: os.stat_result,
    before_publish: Callable[[], None],
) -> None:
    destination = entry.path
    directory = _PublicationDirectory.open(destination.parent)
    temporary: str | None = None
    with ExitStack() as cleanup:
        cleanup.callback(directory.close)
        try:
            temporary, descriptor = _allocate_temporary(directory)
            staged_state = _stage_bytes(descriptor, candidate)
            directory.check(destination.parent, initial_parent)
            locked_parent = entry.ensure_lock(cleanup)
            before_publish()
            directory.check(destination.parent, locked_parent)
            if entry.track_rollback:
                entry.prepare(directory, overwrite=overwrite)
            if directory.fd is None:
                # Windows can update the staging file's modification time when the writer closes.
                closed_state = os.lstat(directory.name(temporary))
                if not os.path.samestat(staged_state, closed_state):
                    temporary = None
                    raise PublicationError(RejectionCode.OUTPUT_CHANGED, "temporary output changed")
                staged_state = closed_state
            if overwrite:
                directory.replace(temporary, destination.name)
            else:
                directory.publish_new(temporary, destination.name)
            entry.published = _published_identity(staged_state)
            if not overwrite and directory.fd is not None:
                entry.remove_linked_temporary(temporary, directory.fd)
            temporary = None
            if directory.fd is not None:
                _sync_directory(directory.fd, destination)
        finally:
            if temporary is not None:
                # Preserve the original failure if cleanup also fails.
                with suppress(OSError):
                    directory.discard(temporary)


def _file_identity(state: os.stat_result) -> tuple[int, int, int, int, int]:
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def _check_identity(source: Path, stream: BinaryIO, initial: os.stat_result) -> None:
    try:
        current_path = source.stat()
    except OSError as error:
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input path changed during verification"
        ) from error
    expected = _file_identity(initial)
    if (
        _file_identity(os.fstat(stream.fileno())) != expected
        or _file_identity(current_path) != expected
    ):
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input identity changed during verification"
        )


def _check_snapshot(
    source: Path, stream: BinaryIO, initial: os.stat_result, expected_sha256: str
) -> None:
    _check_identity(source, stream, initial)
    stream.seek(0)
    digest = hashlib.sha256()
    # Read at most one extra byte to detect growth.
    remaining = initial.st_size + 1
    while remaining and (block := stream.read(min(_SNAPSHOT_BLOCK_SIZE, remaining))):
        digest.update(block)
        remaining -= len(block)
    if remaining != 1:
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input size changed during verification"
        )
    _check_identity(source, stream, initial)
    if digest.hexdigest() != expected_sha256:
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input bytes changed during verification"
        )


def _read_snapshot(stream: BufferedIOBase, initial: os.stat_result, max_input_bytes: int) -> bytes:
    if initial.st_size > max_input_bytes:
        raise PublicationError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")
    original = read_bounded_input(stream, max_input_bytes + 1)
    if len(original) > max_input_bytes:
        raise PublicationError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")
    return original


def _publish_verified(
    source: Path,
    entry: _PublicationEntry,
    expected_sha256: str,
    produce: Callable[[bytes, DocumentInventory], bytes],
    options: PublicationOptions,
) -> tuple[PublicationResult, DocumentInventory]:
    destination = entry.path
    overwrite = options.overwrite
    policy = options.policy
    try:
        with open_regular_input(source) as stream:
            initial_destination_parent = destination.parent.stat()
            initial = os.fstat(stream.fileno())
            original = _read_snapshot(stream, initial, policy.max_input_bytes)
            digest = hashlib.sha256(original).hexdigest()
            if digest != expected_sha256:
                raise PublicationError(
                    RejectionCode.SOURCE_CHANGED, "input differs from the planned hash"
                )
            _check_snapshot(source, stream, initial, digest)
            _check_destination(source, destination, overwrite, initial)
            # Re-inspecting the snapshot rejects an input that stopped qualifying since planning.
            inventory = inspect_bytes(original, policy)
            _check_snapshot(source, stream, initial, digest)
            candidate = produce(original, inventory)
            _check_snapshot(source, stream, initial, digest)
            _check_destination(source, destination, overwrite, initial)
            if len(candidate) > policy.max_output_bytes:
                raise PublicationError(
                    RejectionCode.RESOURCE_LIMIT, "candidate exceeds output byte limit"
                )

            def before_publish() -> None:
                _check_snapshot(source, stream, initial, digest)
                _check_destination(source, destination, overwrite, initial)

            _publish_bytes(entry, candidate, overwrite, initial_destination_parent, before_publish)
    except InspectionError as error:
        if error.code != RejectionCode.INPUT_IO:
            raise
        raise PublicationError(error.code, str(error)) from error
    except OSError as error:
        raise PublicationError(
            RejectionCode.OUTPUT_IO, f"cannot publish output: {error}"
        ) from error
    publication = PublicationResult(
        destination=destination,
        input_sha256=digest,
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        unchanged=candidate == original,
    )
    return publication, inventory


def publish_comment_probe(
    source: Path,
    destination: Path,
    expected_sha256: str,
    edited: ObjectRef | None,
    *,
    options: PublicationOptions | None = None,
) -> PublicationResult:
    """Publish a verified comment probe or byte-identical no-op atomically."""
    selected = options or PublicationOptions()
    limits = selected.policy

    def produce(original: bytes, inventory: DocumentInventory) -> bytes:
        if edited is None:
            return original
        candidate = append_comment_revision(original, edited, inventory.input_sha256, policy=limits)
        verify_comment_candidate(original, candidate, edited, policy=limits)
        return candidate

    publication, _ = _publish_verified(
        source, _PublicationEntry(destination), expected_sha256, produce, selected
    )
    return publication


def publish_content_revision(
    source: Path,
    destination: Path,
    expected_sha256: str,
    revision: ContentRevision | None,
    *,
    options: PublicationOptions | None = None,
) -> PublicationResult:
    """Publish one verified stream patch revision or a byte-identical no-op."""
    revisions = (revision,) if revision is not None else None
    return publish_content_batch_revision(
        source, destination, expected_sha256, revisions, options=options
    )


def publish_content_batch_revision(
    source: Path,
    destination: Path,
    expected_sha256: str,
    revisions: Sequence[ContentRevision] | None,
    *,
    options: PublicationOptions | None = None,
) -> PublicationResult:
    """Publish one verified multi-stream revision or a byte-identical no-op."""
    planned = tuple(revisions) if revisions is not None else None
    selected = options or PublicationOptions()
    limits = selected.policy

    def produce(original: bytes, inventory: DocumentInventory) -> bytes:
        if planned is None:
            return original
        candidate = append_content_batch_revision(
            original, inventory.input_sha256, planned, policy=limits
        )
        verify_content_batch_candidate(original, candidate, planned, policy=limits)
        return candidate

    publication, _ = _publish_verified(
        source, _PublicationEntry(destination), expected_sha256, produce, selected
    )
    return publication


@dataclass(frozen=True, slots=True)
class TransformResult:
    """Report whether a plan was published, partial, unchanged, or rejected."""

    status: Literal["complete", "unchanged", "partial", "rejected"]
    plan: TransformPlan
    publication: PublicationResult | None
    verification: VerificationReport | None = None


def apply_transform(
    source: Path,
    plan: TransformPlan,
    destination: Path,
    *,
    options: PublicationOptions | None = None,
) -> TransformResult:
    """Write, verify, and atomically publish a planned transformation."""
    if plan.rejected:
        return TransformResult("rejected", plan, None)
    result, _, _ = _apply_transform(
        source, plan, _PublicationEntry(destination), options or PublicationOptions()
    )
    return result


def _apply_transform(
    source: Path,
    plan: TransformPlan,
    entry: _PublicationEntry,
    options: PublicationOptions,
) -> tuple[TransformResult, DocumentInventory, DocumentInventory]:
    limits = options.policy
    verification: VerificationReport
    output_inventory: DocumentInventory

    def produce(original: bytes, inventory: DocumentInventory) -> bytes:
        nonlocal verification, output_inventory
        candidate = original
        if not plan.unchanged:
            candidate = _append_content_batch_revision(
                original,
                plan.input_sha256,
                plan.revisions,
                policy=limits,
                isolation=plan.isolation,
                canvases=plan.canvases,
                object_revisions=plan.object_revisions,
                source_inventory=inventory,
            )
        verification, output_inventory = _verify_transform_with_inventory(
            original, candidate, plan, limits, source_inventory=inventory
        )
        return candidate

    publication, source_inventory = _publish_verified(
        source, entry, plan.input_sha256, produce, options
    )
    result = TransformResult(
        "partial" if plan.partial else "unchanged" if publication.unchanged else "complete",
        plan,
        publication,
        verification,
    )
    return result, source_inventory, output_inventory
