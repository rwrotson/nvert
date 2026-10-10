import hashlib
from collections.abc import Sequence

from nvert.services.pdf_v2.types import ContentPatch, ObjectRef


class PatchError(Exception):
    """Report a rejected decoded-content patch set."""


def apply_content_patches(
    original: bytes,
    stream: ObjectRef,
    expected_sha256: str,
    patches: Sequence[ContentPatch],
) -> bytes:
    """Apply disjoint patches against verified original decoded bytes."""
    if hashlib.sha256(original).hexdigest() != expected_sha256:
        raise PatchError("decoded stream hash changed")
    ordered = sorted(patches, key=lambda patch: patch.source.offset)
    result = bytearray()
    previous_end = 0
    previous_offset: int | None = None
    for patch in ordered:
        span = patch.source
        end = span.offset + span.length
        if span.stream != stream:
            raise PatchError("patch belongs to a different stream")
        if span.offset < 0 or span.length < 0 or end > len(original):
            raise PatchError("patch span is outside the decoded stream")
        if span.offset < previous_end or span.offset == previous_offset:
            raise PatchError("patch spans overlap")
        if hashlib.sha256(original[span.offset : end]).hexdigest() != span.sha256:
            raise PatchError("patch source bytes changed")
        result.extend(original[previous_end : span.offset])
        result.extend(patch.replacement)
        previous_end = end
        previous_offset = span.offset
    result.extend(original[previous_end:])
    return bytes(result)
