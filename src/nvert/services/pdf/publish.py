import errno
import hashlib
import os
import secrets
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Final, Literal

from nvert.services.pdf.errors import InspectionError, PublicationError, RejectionCode
from nvert.services.pdf.inspect import inspect_bytes, open_regular_input
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.types import (
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    VerificationReport,
)
from nvert.services.pdf.verify import verify_comment_candidate, verify_content_batch_candidate
from nvert.services.pdf.verify_transform import verify_transform
from nvert.services.pdf.writer import append_comment_revision, append_content_batch_revision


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


def _check_destination(source: Path, destination: Path, overwrite: bool) -> None:
    if source.resolve() == destination.resolve():
        raise PublicationError(RejectionCode.OUTPUT_COLLISION, "output resolves to input")
    if destination.exists() and os.path.samefile(source, destination):
        raise PublicationError(RejectionCode.OUTPUT_COLLISION, "output is a hardlink to input")
    # lexists also reports a dangling symlink, which os.link would refuse to replace.
    if os.path.lexists(destination) and not overwrite:
        raise PublicationError(RejectionCode.OUTPUT_EXISTS, "output already exists")


# The process umask applies, as for any newly created file.
_OUTPUT_MODE: Final[int] = 0o666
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


def _publish_bytes(
    destination: Path,
    candidate: bytes,
    overwrite: bool,
    before_publish: Callable[[int], None],
) -> None:
    directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    temporary: str | None = None
    expected_sha256 = hashlib.sha256(candidate).digest()
    try:
        for _ in range(10):
            name = f".nvert-{secrets.token_hex(16)}.tmp"
            try:
                descriptor = os.open(
                    name, os.O_RDWR | os.O_CREAT | os.O_EXCL, _OUTPUT_MODE, dir_fd=directory_fd
                )
            except FileExistsError:
                continue
            temporary = name
            break
        else:
            raise PublicationError(RejectionCode.OUTPUT_IO, "cannot allocate temporary output")
        with os.fdopen(descriptor, "w+b") as stream:
            stream.write(candidate)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if hashlib.file_digest(stream, "sha256").digest() != expected_sha256:
                raise PublicationError(
                    RejectionCode.PRESERVATION_CHECK_FAILED,
                    "temporary output differs from verified candidate",
                )
        before_publish(directory_fd)
        if overwrite:
            os.replace(
                temporary,
                destination.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        else:
            try:
                os.link(
                    temporary,
                    destination.name,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                )
            except FileExistsError as error:
                # Another process created the destination after the final check.
                raise PublicationError(
                    RejectionCode.OUTPUT_EXISTS, "output already exists"
                ) from error
            os.unlink(temporary, dir_fd=directory_fd)
        temporary = None
        _sync_directory(directory_fd, destination)
    finally:
        try:
            if temporary is not None:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)


def _check_destination_parent(
    destination: Path, directory_fd: int, initial: os.stat_result
) -> None:
    try:
        original = os.fstat(directory_fd)
        current = destination.parent.stat()
    except OSError as error:
        raise PublicationError(RejectionCode.OUTPUT_CHANGED, "output directory changed") from error
    identities = {(state.st_dev, state.st_ino) for state in (initial, original, current)}
    if len(identities) != 1:
        raise PublicationError(RejectionCode.OUTPUT_CHANGED, "output directory changed")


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
    current = stream.read(initial.st_size + 1)
    if len(current) != initial.st_size:
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input size changed during verification"
        )
    current_sha256 = hashlib.sha256(current).hexdigest()
    _check_identity(source, stream, initial)
    if current_sha256 != expected_sha256:
        raise PublicationError(
            RejectionCode.SOURCE_CHANGED, "input bytes changed during verification"
        )


def _publish_verified(
    source: Path,
    destination: Path,
    expected_sha256: str,
    produce: Callable[[bytes, str], bytes],
    options: PublicationOptions,
) -> PublicationResult:
    overwrite = options.overwrite
    policy = options.policy
    _check_destination(source, destination, overwrite)
    try:
        initial_destination_parent = destination.parent.stat()
        with open_regular_input(source) as stream:
            initial = os.fstat(stream.fileno())
            if initial.st_size > policy.max_input_bytes:
                raise PublicationError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")
            original = stream.read(policy.max_input_bytes + 1)
            if len(original) > policy.max_input_bytes:
                raise PublicationError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")
            digest = hashlib.sha256(original).hexdigest()
            if digest != expected_sha256:
                raise PublicationError(
                    RejectionCode.SOURCE_CHANGED, "input differs from the planned hash"
                )
            _check_snapshot(source, stream, initial, digest)
            # Re-inspecting the snapshot rejects an input that stopped qualifying since planning.
            inspect_bytes(original, policy)
            _check_snapshot(source, stream, initial, digest)
            candidate = produce(original, digest)
            _check_snapshot(source, stream, initial, digest)
            _check_destination(source, destination, overwrite)

            def before_publish(directory_fd: int) -> None:
                _check_snapshot(source, stream, initial, digest)
                _check_destination_parent(destination, directory_fd, initial_destination_parent)
                _check_destination(source, destination, overwrite)

            _publish_bytes(destination, candidate, overwrite, before_publish)
    except InspectionError as error:
        if error.code != RejectionCode.INPUT_IO:
            raise
        raise PublicationError(error.code, str(error)) from error
    except OSError as error:
        raise PublicationError(
            RejectionCode.OUTPUT_IO, f"cannot publish output: {error}"
        ) from error
    return PublicationResult(
        destination=destination,
        input_sha256=digest,
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        unchanged=candidate == original,
    )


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

    def produce(original: bytes, digest: str) -> bytes:
        if edited is None:
            return original
        candidate = append_comment_revision(original, edited, digest, policy=limits)
        verify_comment_candidate(original, candidate, edited, policy=limits)
        return candidate

    return _publish_verified(source, destination, expected_sha256, produce, selected)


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

    def produce(original: bytes, digest: str) -> bytes:
        if planned is None:
            return original
        candidate = append_content_batch_revision(original, digest, planned, policy=limits)
        verify_content_batch_candidate(original, candidate, planned, policy=limits)
        return candidate

    return _publish_verified(source, destination, expected_sha256, produce, selected)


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
    selected = options or PublicationOptions()
    limits = selected.policy
    verification: VerificationReport | None = None

    def produce(original: bytes, digest: str) -> bytes:
        nonlocal verification
        if plan.unchanged:
            verification = verify_transform(original, original, plan, policy=limits)
            return original
        candidate = append_content_batch_revision(
            original,
            digest,
            plan.revisions,
            policy=limits,
            isolation=plan.isolation,
            canvases=plan.canvases,
            object_revisions=plan.object_revisions,
        )
        verification = verify_transform(original, candidate, plan, policy=limits)
        return candidate

    publication = _publish_verified(source, destination, plan.input_sha256, produce, selected)
    return TransformResult(
        "partial" if plan.partial else "unchanged" if publication.unchanged else "complete",
        plan,
        publication,
        verification,
    )
