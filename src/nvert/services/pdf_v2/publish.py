import hashlib
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.types import ContentRevision, InspectionPolicy, ObjectRef
from nvert.services.pdf_v2.verify import verify_comment_candidate, verify_content_batch_candidate
from nvert.services.pdf_v2.writer import append_comment_revision, append_content_batch_revision


class PublicationError(Exception):
    """Describe a rejected or failed atomic publication."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class PublicationResult:
    """Record the hashes and location of a verified published output."""

    destination: Path
    input_sha256: str
    output_sha256: str
    unchanged: bool


def _check_destination(source: Path, destination: Path, overwrite: bool) -> None:
    if source.resolve() == destination.resolve():
        raise PublicationError("OUTPUT_COLLISION", "output resolves to input")
    if destination.exists() and os.path.samefile(source, destination):
        raise PublicationError("OUTPUT_COLLISION", "output is a hardlink to input")
    if destination.exists() and not overwrite:
        raise PublicationError("OUTPUT_EXISTS", "output already exists")


def _publish_bytes(
    destination: Path,
    candidate: bytes,
    overwrite: bool,
    before_publish: Callable[[], None],
) -> None:
    temporary: Path | None = None
    expected_sha256 = hashlib.sha256(candidate).digest()
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b", prefix=".nvert-", suffix=".tmp", dir=destination.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(candidate)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if hashlib.file_digest(stream, "sha256").digest() != expected_sha256:
                raise PublicationError(
                    "PRESERVATION_CHECK_FAILED", "temporary output differs from verified candidate"
                )
        before_publish()
        if overwrite:
            os.replace(temporary, destination)
        else:
            os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _file_identity(state: os.stat_result) -> tuple[int, int, int, int, int]:
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def _check_snapshot(
    source: Path, stream: BinaryIO, initial: os.stat_result, expected_sha256: str
) -> None:
    try:
        current_path = source.stat()
    except OSError as error:
        raise PublicationError(
            "SOURCE_CHANGED", "input path changed during verification"
        ) from error
    if _file_identity(os.fstat(stream.fileno())) != _file_identity(initial) or _file_identity(
        current_path
    ) != _file_identity(initial):
        raise PublicationError("SOURCE_CHANGED", "input identity changed during verification")
    stream.seek(0)
    current = stream.read(initial.st_size + 1)
    if len(current) != initial.st_size:
        raise PublicationError("SOURCE_CHANGED", "input size changed during verification")
    current_sha256 = hashlib.sha256(current).hexdigest()
    try:
        current_path = source.stat()
    except OSError as error:
        raise PublicationError(
            "SOURCE_CHANGED", "input path changed during verification"
        ) from error
    if _file_identity(os.fstat(stream.fileno())) != _file_identity(initial) or _file_identity(
        current_path
    ) != _file_identity(initial):
        raise PublicationError("SOURCE_CHANGED", "input identity changed during verification")
    if current_sha256 != expected_sha256:
        raise PublicationError("SOURCE_CHANGED", "input bytes changed during verification")


def _publish_verified(
    source: Path,
    destination: Path,
    expected_sha256: str,
    produce: Callable[[bytes, str], bytes],
    *,
    overwrite: bool = False,
) -> PublicationResult:
    _check_destination(source, destination, overwrite)
    try:
        with source.open("rb") as stream:
            initial = os.fstat(stream.fileno())
            policy = InspectionPolicy()
            if initial.st_size > policy.max_input_bytes:
                raise PublicationError("RESOURCE_LIMIT", "input exceeds byte limit")
            original = stream.read(policy.max_input_bytes + 1)
            if len(original) > policy.max_input_bytes:
                raise PublicationError("RESOURCE_LIMIT", "input exceeds byte limit")
            digest = hashlib.sha256(original).hexdigest()
            if digest != expected_sha256:
                raise PublicationError("SOURCE_CHANGED", "input differs from the planned hash")
            _check_snapshot(source, stream, initial, digest)
            inventory = inspect_bytes(original, policy)
            _check_snapshot(source, stream, initial, digest)
            if inventory.signed:
                raise PublicationError("SIGNED_INPUT", "signed input is inspect-only")
            candidate = produce(original, digest)
            _check_snapshot(source, stream, initial, digest)
            _check_destination(source, destination, overwrite)

            def before_publish() -> None:
                _check_snapshot(source, stream, initial, digest)
                _check_destination(source, destination, overwrite)

            _publish_bytes(destination, candidate, overwrite, before_publish)
    except OSError as error:
        raise PublicationError("OUTPUT_IO", f"cannot publish output: {error}") from error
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
    overwrite: bool = False,
) -> PublicationResult:
    """Publish a verified comment probe or byte-identical no-op atomically."""

    def produce(original: bytes, digest: str) -> bytes:
        if edited is None:
            return original
        candidate = append_comment_revision(original, edited, digest)
        verify_comment_candidate(original, candidate, edited)
        return candidate

    return _publish_verified(source, destination, expected_sha256, produce, overwrite=overwrite)


def publish_content_revision(
    source: Path,
    destination: Path,
    expected_sha256: str,
    revision: ContentRevision | None,
    *,
    overwrite: bool = False,
) -> PublicationResult:
    """Publish one verified stream patch revision or a byte-identical no-op."""
    revisions = (revision,) if revision is not None else None
    return publish_content_batch_revision(
        source, destination, expected_sha256, revisions, overwrite=overwrite
    )


def publish_content_batch_revision(
    source: Path,
    destination: Path,
    expected_sha256: str,
    revisions: Sequence[ContentRevision] | None,
    *,
    overwrite: bool = False,
) -> PublicationResult:
    """Publish one verified multi-stream revision or a byte-identical no-op."""
    planned = tuple(revisions) if revisions is not None else None

    def produce(original: bytes, digest: str) -> bytes:
        if planned is None:
            return original
        candidate = append_content_batch_revision(original, digest, planned)
        verify_content_batch_candidate(original, candidate, planned)
        return candidate

    return _publish_verified(source, destination, expected_sha256, produce, overwrite=overwrite)
