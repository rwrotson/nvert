from nvert.services.pdf_v2.colors import ColorFamily
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.inline_syntax import (
    DCT_FILTERS,
    InlineImage,
    decode_inline_samples,
    has_end_word,
    scan_inline_images,
)
from nvert.services.pdf_v2.operations import Background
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
    if (
        before.header != after.header
        or before.trailer != after.trailer
        or before.family != after.family
        or before.channels != after.channels
        or before.bits != after.bits
        or before.width != after.width
        or before.height != after.height
        or before.filters != after.filters
        or before.samples != after.samples
        or before.stencil != after.stencil
        or before.decode_present != after.decode_present
        or before.decode_reversals != after.decode_reversals
        or before.params_present != after.params_present
        or before.predictor != after.predictor
    ):
        raise fail("inline image parameters changed")
    if plan.images != "recolor" or not selected or isinstance(plan.operation, Background):
        if after.data != before.data:
            raise fail("inline image pixels differ from operation")
        return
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
            original, (before.bits, before.width), plan.operation, before.decode_reversals
        )
        if before.bits != _IMAGE_BITS
        else expected_image_bytes(original, family, plan.operation, before.decode_reversals)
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
    direct_refs = {ref for page in inventory.page_contents for ref in page.streams}
    selected = executed | {revision.stream for revision in plan.revisions}
    refs = (
        direct_refs
        | {item.stream for item in inventory.resource_streams}
        | set(inventory.glyph_streams)
    )
    for ref in refs:
        _check_inline_stream(decoders, (ref, ref), plan, clear_codes, selected=ref in selected)
    for clone in plan.isolation.clones:
        _check_inline_stream(decoders, (clone.source, clone.new), plan, clear_codes, selected=True)


def _check_inline_stream(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    refs: tuple[ObjectRef, ObjectRef],
    plan: TransformPlan,
    clear_codes: int,
    *,
    selected: bool,
) -> None:
    source, candidate = refs
    try:
        original = scan_inline_images(
            decoders[0].decode_stream(source), max_lzw_clear_codes=clear_codes
        )
        updated = scan_inline_images(
            decoders[1].decode_stream(candidate), max_lzw_clear_codes=clear_codes
        )
    except ValueError as error:
        raise fail("inline image syntax is unsupported") from error
    if len(original) != len(updated):
        raise fail("inline image count changed")
    for before, after in zip(original, updated, strict=True):
        _check_inline_pair(before, after, plan, clear_codes, selected=selected)
