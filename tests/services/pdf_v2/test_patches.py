import hashlib
from dataclasses import replace

import pytest

from nvert.services.pdf_v2.errors import (
    PatchError,
    RejectionCode,
)
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.types import (
    ContentPatch,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)

STREAM = ObjectRef(7, 2)


def _patch(
    original: bytes,
    offset: int,
    length: int,
    replacement: bytes,
    *,
    stream: ObjectRef = STREAM,
) -> ContentPatch:
    return ContentPatch(
        source=SourceSpan(
            stream=stream,
            offset=offset,
            length=length,
            role="test_operand",
            sha256=hashlib.sha256(original[offset : offset + length]).hexdigest(),
        ),
        replacement=replacement,
    )


def _apply(original: bytes, patches: tuple[ContentPatch, ...]) -> bytes:
    return apply_content_patches(original, STREAM, hashlib.sha256(original).hexdigest(), patches)


def _wrong_hash_patch() -> ContentPatch:
    patch = _patch(b"abcdef", 0, 2, b"X")
    return replace(patch, source=replace(patch.source, sha256="0" * 64))


def test_content_patches_preserve_unselected_bytes_and_original_offsets() -> None:
    original = b"% retain\r\n1.000 0 rg\n10 10 m\n"
    later = _patch(original, original.index(b"10 10"), 5, b"20 20")
    earlier = _patch(original, original.index(b"1.000"), 5, b"0.5")

    assert _apply(original, (later, earlier)) == b"% retain\r\n0.5 0 rg\n20 20 m\n"
    assert _apply(original, ()) == original


def test_content_patch_inserts_at_stream_end() -> None:
    original = b"1 0 0 rg\n"

    assert _apply(original, (_patch(original, len(original), 0, b"% note\n"),)) == (
        original + b"% note\n"
    )


def test_content_patch_checks_final_size_before_building_output() -> None:
    original = b"x"
    replacement = b"y" * InspectionPolicy().max_page_content_bytes

    assert len(_apply(original, (_patch(original, 0, 1, replacement),))) == len(replacement)
    with pytest.raises(PatchError) as caught:
        _apply(original, (_patch(original, 0, 1, replacement + b"y"),))
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT


def test_content_patches_reject_changed_stream() -> None:
    original = b"1 0 0 rg\n"

    with pytest.raises(PatchError, match="decoded stream hash changed"):
        apply_content_patches(original + b"Q", STREAM, hashlib.sha256(original).hexdigest(), ())


@pytest.mark.parametrize(
    ("patches", "message"),
    [
        ((_patch(b"abcdef", 0, 2, b"X", stream=ObjectRef(7, 0)),), "different stream"),
        ((_patch(b"abcdef", -1, 1, b"X"),), "outside"),
        ((_patch(b"abcdef", 5, 2, b"X"),), "outside"),
        ((_wrong_hash_patch(),), "source bytes changed"),
        ((_patch(b"abcdef", 0, 3, b"X"), _patch(b"abcdef", 2, 2, b"Y")), "overlap"),
        ((_patch(b"abcdef", 2, 0, b"X"), _patch(b"abcdef", 2, 0, b"Y")), "overlap"),
    ],
)
def test_content_patches_reject_invalid_requests(
    patches: tuple[ContentPatch, ...], message: str
) -> None:
    with pytest.raises(PatchError, match=message):
        _apply(b"abcdef", patches)
