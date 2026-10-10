import hashlib
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from nvert.services.pdf_v2.types import ContentRevision, ObjectRef
from nvert.services.pdf_v2.verify import verify_comment_candidate, verify_content_patch_candidate
from nvert.services.pdf_v2.writer import append_comment_revision, append_content_patch_revision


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


def _publish_bytes(destination: Path, candidate: bytes, overwrite: bool) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".nvert-", suffix=".tmp", dir=destination.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(candidate)
            stream.flush()
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(temporary, destination)
        else:
            os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
        original = source.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        if digest != expected_sha256:
            raise PublicationError("SOURCE_CHANGED", "input differs from the planned hash")
        candidate = produce(original, digest)
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise PublicationError("SOURCE_CHANGED", "input changed during verification")
        _check_destination(source, destination, overwrite)
        _publish_bytes(destination, candidate, overwrite)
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

    def produce(original: bytes, digest: str) -> bytes:
        if revision is None:
            return original
        candidate = append_content_patch_revision(
            original,
            revision.stream,
            digest,
            revision.decoded_sha256,
            revision.patches,
        )
        verify_content_patch_candidate(
            original,
            candidate,
            revision.stream,
            revision.decoded_sha256,
            revision.patches,
        )
        return candidate

    return _publish_verified(source, destination, expected_sha256, produce, overwrite=overwrite)
