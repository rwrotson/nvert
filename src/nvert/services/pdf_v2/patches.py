import hashlib
from collections.abc import Sequence

from nvert.services.pdf_v2.errors import PatchError, RejectionCode
from nvert.services.pdf_v2.types import ContentPatch, InspectionPolicy, ObjectRef


def _build_patched_bytes(
    original: bytes, ordered: list[ContentPatch], output_size: int, limit: int
) -> bytes:
    if output_size > limit:
        raise PatchError(RejectionCode.RESOURCE_LIMIT, "decoded content output exceeds byte limit")
    result = bytearray()
    previous_end = 0
    for patch in ordered:
        span = patch.source
        end = span.offset + span.length
        result.extend(original[previous_end : span.offset])
        result.extend(patch.replacement)
        previous_end = end
    result.extend(original[previous_end:])
    return bytes(result)


def apply_content_patches(
    original: bytes,
    stream: ObjectRef,
    expected_sha256: str,
    patches: Sequence[ContentPatch],
    *,
    policy: InspectionPolicy | None = None,
) -> bytes:
    """Apply disjoint patches against verified original decoded bytes."""
    if hashlib.sha256(original).hexdigest() != expected_sha256:
        raise PatchError(RejectionCode.SOURCE_CHANGED, "decoded stream hash changed")
    ordered = sorted(patches, key=lambda patch: patch.source.offset)
    output_size = len(original)
    previous_end = 0
    previous_offset: int | None = None
    for patch in ordered:
        span = patch.source
        end = span.offset + span.length
        if span.stream != stream:
            raise PatchError(RejectionCode.INVALID_PLAN, "patch belongs to a different stream")
        if span.offset < 0 or span.length < 0 or end > len(original):
            raise PatchError(RejectionCode.INVALID_PLAN, "patch span is outside the decoded stream")
        if span.offset < previous_end or span.offset == previous_offset:
            raise PatchError(RejectionCode.INVALID_PLAN, "patch spans overlap")
        if hashlib.sha256(original[span.offset : end]).hexdigest() != span.sha256:
            raise PatchError(RejectionCode.SOURCE_CHANGED, "patch source bytes changed")
        output_size += len(patch.replacement) - span.length
        previous_end = end
        previous_offset = span.offset
    limit = (policy or InspectionPolicy()).max_page_content_bytes
    return _build_patched_bytes(original, ordered, output_size, limit)
