from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import Final, final

from pypdf.generic import DictionaryObject, IndirectObject, PdfObject

from nvert.services.pdf.colors import ColorFamily
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.inline_syntax import (
    DCT_FILTERS,
    PRESERVED_FILTERS,
    InlineImage,
    decode_inline_samples,
    has_end_word,
    resolve_named_inline,
    scan_inline_images,
)
from nvert.services.pdf.operations import Background, PaintOperation
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.types import (
    DocumentInventory,
    ObjectRef,
    PageResources,
)
from nvert.services.pdf.verify_common import (
    fail,
)
from nvert.services.pdf.verify_images import (
    _expected_indexed_bytes,
    expected_image_bytes,
    expected_packed_bytes,
)

_IMAGE_BITS: Final[int] = 8


@final
@dataclass(frozen=True, slots=True)
class _CheckContext:
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder]
    plan: TransformPlan
    clear_codes: int
    selected: set[ObjectRef]


def _check_recolor_format(image: InlineImage) -> ColorFamily:
    if image.family not in ("DeviceGray", "DeviceRGB"):
        raise fail("inline image color space recoloring is unsupported")
    if any(name in DCT_FILTERS for name in image.filters):
        raise fail("inline JPEG recoloring is unsupported")
    if any(name in PRESERVED_FILTERS for name in image.filters):
        raise fail("inline compressed image recoloring is unsupported")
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
    _check_inline_recolor_source(before)
    try:
        original = decode_inline_samples(before, max_lzw_clear_codes=clear_codes)
        updated = decode_inline_samples(after, max_lzw_clear_codes=clear_codes)
    except ValueError as error:
        raise fail("inline image data is unsupported") from error
    expected = _expected_inline_samples(before, original, operation)
    if updated != expected or (expected == original and after.data != before.data):
        raise fail("inline image pixels differ from operation")
    if has_end_word(after.data) and not has_end_word(before.data):
        raise fail("revised inline image data contains an EI word")


def _check_inline_recolor_source(before: InlineImage) -> None:
    if any(name in PRESERVED_FILTERS for name in before.filters):
        raise fail("inline compressed image recoloring is unsupported")
    if before.family == "Indexed":
        if before.palette is None:
            raise fail("inline image color space recoloring is unsupported")
        if before.decode_present:
            raise fail("inline Indexed Decode is unsupported")
    if before.family != "Indexed":
        _check_recolor_format(before)
    if before.decode_reversals is None:
        raise fail("inline image Decode recoloring is unsupported")


def _expected_inline_samples(
    before: InlineImage, original: bytes, operation: PaintOperation
) -> bytes:
    if before.family == "Indexed" and before.palette is not None:
        if before.bits == _IMAGE_BITS:
            return _expected_indexed_bytes(original, *before.palette, operation)
        return expected_packed_bytes(
            original, (before.bits, before.width), operation, (), before.palette
        )
    if before.bits != _IMAGE_BITS:
        return expected_packed_bytes(
            original, (before.bits, before.width), operation, before.decode_reversals or ()
        )
    return expected_image_bytes(
        original, _check_recolor_format(before), operation, before.decode_reversals or ()
    )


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
    forms = {item.stream for item in inventory.resource_streams if item.kind == "form"}
    context = _CheckContext(decoders, plan, clear_codes, selected)
    for page_index, page in enumerate(inventory.page_contents):
        _check_inline_page(
            context,
            page.streams,
            _page_resolver(decoders[0], inventory.page_resources[page_index]),
        )
    for ref in {item.stream for item in inventory.resource_streams} | set(inventory.glyph_streams):
        if ref not in selected:
            continue
        streams = (decoders[0].decode_stream(ref), decoders[1].decode_stream(ref))
        resolver = _resource_resolver(decoders[0], ref) if ref in forms else None
        _check_inline_bytes(streams, plan, clear_codes, _everywhere(selected=True), resolver)
    for clone in plan.isolation.clones:
        streams = (decoders[0].decode_stream(clone.source), decoders[1].decode_stream(clone.new))
        clone_page_index = next(
            (
                index
                for index, page in enumerate(inventory.page_contents)
                if clone.source in page.streams
            ),
            None,
        )
        resolver = None
        if clone_page_index is not None:
            resolver = _page_resolver(decoders[0], inventory.page_resources[clone_page_index])
        elif clone.source in forms:
            resolver = _resource_resolver(decoders[0], clone.source)
        _check_inline_bytes(streams, plan, clear_codes, _everywhere(selected=True), resolver)


def _page_resolver(
    decoder: IndependentContentDecoder, page: PageResources
) -> Callable[[InlineImage], InlineImage]:
    return _resource_resolver(decoder, page.owner)


def _resource_resolver(
    decoder: IndependentContentDecoder, owner_ref: ObjectRef | None
) -> Callable[[InlineImage], InlineImage]:
    def resolve(image: InlineImage) -> InlineImage:
        if owner_ref is None or image.resource_name is None:
            raise ValueError("inline image has no page color resources")
        owner = IndirectObject(owner_ref.number, owner_ref.generation, decoder.reader).get_object()
        if not isinstance(owner, DictionaryObject):
            raise ValueError("inline image resource owner is invalid")
        resources = resolved_get(owner, "/Resources")
        colors = (
            resolved_get(resources, "/ColorSpace")
            if isinstance(resources, DictionaryObject)
            else None
        )
        value = (
            resolved_get(colors, image.resource_name)
            if isinstance(colors, DictionaryObject)
            else None
        )
        if not isinstance(value, PdfObject):
            raise ValueError("inline image color space resource is missing")
        return resolve_named_inline(image, value)

    return resolve


def _everywhere(*, selected: bool) -> Callable[[int], bool]:
    return lambda _offset: selected


def _check_inline_page(
    context: _CheckContext,
    refs: tuple[ObjectRef, ...],
    resolver: Callable[[InlineImage], InlineImage],
) -> None:
    # A page's content is the concatenation of its streams, which may split composite operands.
    original = [context.decoders[0].decode_stream(ref) for ref in refs]
    updated = [context.decoders[1].decode_stream(ref) for ref in refs]
    ends = tuple(accumulate(len(part) + 1 for part in original))

    def owner_selected(offset: int) -> bool:
        return refs[min(bisect_right(ends, offset), len(refs) - 1)] in context.selected

    _check_inline_bytes(
        (b"\n".join(original), b"\n".join(updated)),
        context.plan,
        context.clear_codes,
        owner_selected,
        resolver,
    )


def _check_inline_bytes(
    streams: tuple[bytes, bytes],
    plan: TransformPlan,
    clear_codes: int,
    is_selected: Callable[[int], bool],
    resolver: Callable[[InlineImage], InlineImage] | None = None,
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
        checked_before, checked_after = before, after
        if selected and plan.images == "recolor" and before.family == "Named":
            if resolver is None:
                raise fail("named inline image has no page resources")
            try:
                checked_before, checked_after = resolver(before), resolver(after)
            except ValueError as error:
                raise fail("named inline color space is unsupported") from error
        _check_inline_pair(checked_before, checked_after, plan, clear_codes, selected=selected)
