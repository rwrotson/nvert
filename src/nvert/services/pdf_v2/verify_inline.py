from bisect import bisect_right
from collections.abc import Callable
from dataclasses import replace
from itertools import accumulate

from nvert.services.pdf_v2.colors import ColorFamily
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.inline_syntax import (
    DCT_FILTERS,
    InlineImage,
    decode_inline_samples,
    has_end_word,
    scan_inline_images,
)
from nvert.services.pdf_v2.operations import Background, PaintOperation
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import (
    DocumentInventory,
    ObjectRef,
)
from nvert.services.pdf_v2.verify_common import (
    fail,
)
from nvert.services.pdf_v2.verify_images import expected_image_bytes, expected_packed_bytes

_IMAGE_BITS = 8


def _check_recolor_format(image: InlineImage) -> ColorFamily:
    if image.family not in ("DeviceGray", "DeviceRGB"):
        raise fail("inline image color space recoloring is unsupported")
    if any(name in DCT_FILTERS for name in image.filters):
        raise fail("inline JPEG recoloring is unsupported")
    return image.family


def _check_inline_pair(
    before: InlineImage,
    after: InlineImage,
    plan: TransformPlan,
    clear_codes: int,
    *,
    selected: bool,
) -> None:
    if replace(before, offset=after.offset, data=after.data) != after:
        raise fail("inline image parameters changed")
    operation = plan.operation
    if plan.images != "recolor" or not selected or isinstance(operation, Background):
        if after.data != before.data:
            raise fail("inline image pixels differ from operation")
        return
    if before.stencil:
        if after.data != before.data:
            raise fail("inline stencil coverage differs from operation")
        return
    _check_recolored_pair(before, after, operation, clear_codes)


def _check_recolored_pair(
    before: InlineImage, after: InlineImage, operation: PaintOperation, clear_codes: int
) -> None:
    family = _check_recolor_format(before)
    if before.decode_reversals is None:
        raise fail("inline image Decode recoloring is unsupported")
    try:
        original = decode_inline_samples(before, max_lzw_clear_codes=clear_codes)
        updated = decode_inline_samples(after, max_lzw_clear_codes=clear_codes)
    except ValueError as error:
        raise fail("inline image data is unsupported") from error
    expected = (
        expected_packed_bytes(
            original, (before.bits, before.width), operation, before.decode_reversals
        )
        if before.bits != _IMAGE_BITS
        else expected_image_bytes(original, family, operation, before.decode_reversals)
    )
    if updated != expected or (expected == original and after.data != before.data):
        raise fail("inline image pixels differ from operation")
    if has_end_word(after.data) and not has_end_word(before.data):
        raise fail("revised inline image data contains an EI word")


def check_inline_images(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
    executed: set[ObjectRef],
    clear_codes: int,
) -> None:
    """Check every inline image; each one in an unprotected executed stream must be recolored."""
    revised = {revision.stream for revision in plan.revisions}
    cloned_sources = {clone.source for clone in plan.isolation.clones}
    selected = (executed - cloned_sources) | revised
    for page in inventory.page_contents:
        _check_inline_page(decoders, page.streams, plan, clear_codes, selected)
    for ref in {item.stream for item in inventory.resource_streams} | set(inventory.glyph_streams):
        streams = (decoders[0].decode_stream(ref), decoders[1].decode_stream(ref))
        # Identical bytes keep every inline image of an unselected stream, even an unused one
        # whose data is not a content stream.
        if ref not in selected and streams[0] == streams[1]:
            continue
        _check_inline_bytes(streams, plan, clear_codes, _everywhere(selected=ref in selected))
    for clone in plan.isolation.clones:
        streams = (decoders[0].decode_stream(clone.source), decoders[1].decode_stream(clone.new))
        _check_inline_bytes(streams, plan, clear_codes, _everywhere(selected=True))


def _everywhere(*, selected: bool) -> Callable[[int], bool]:
    return lambda _offset: selected


def _check_inline_page(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    refs: tuple[ObjectRef, ...],
    plan: TransformPlan,
    clear_codes: int,
    selected: set[ObjectRef],
) -> None:
    # A page's content is the concatenation of its streams, which may split composite operands.
    original = [decoders[0].decode_stream(ref) for ref in refs]
    updated = [decoders[1].decode_stream(ref) for ref in refs]
    ends = tuple(accumulate(len(part) + 1 for part in original))

    def owner_selected(offset: int) -> bool:
        return refs[min(bisect_right(ends, offset), len(refs) - 1)] in selected

    _check_inline_bytes(
        (b"\n".join(original), b"\n".join(updated)), plan, clear_codes, owner_selected
    )


def _check_inline_bytes(
    streams: tuple[bytes, bytes],
    plan: TransformPlan,
    clear_codes: int,
    is_selected: Callable[[int], bool],
) -> None:
    try:
        original = scan_inline_images(streams[0], max_lzw_clear_codes=clear_codes)
        updated = scan_inline_images(streams[1], max_lzw_clear_codes=clear_codes)
    except ValueError as error:
        raise fail("inline image syntax is unsupported") from error
    if len(original) != len(updated):
        raise fail("inline image count changed")
    for before, after in zip(original, updated, strict=True):
        selected = is_selected(before.offset)
        _check_inline_pair(before, after, plan, clear_codes, selected=selected)
