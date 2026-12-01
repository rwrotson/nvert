import base64
import zlib
from bisect import bisect_right
from dataclasses import dataclass
from typing import Final, final

from pypdf.errors import PdfReadError
from pypdf.generic import DictionaryObject, IndirectObject, PdfObject

from nvert.services.pdf.decode import IndependentContentDecoder, _png_prediction
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import InspectionError
from nvert.services.pdf.images import (
    _IndexedPalette,
    _recolor_indices,
    recolor_packed_gray,
    recolor_samples,
)
from nvert.services.pdf.inline_syntax import (
    DCT_FILTERS,
    FLATE_FILTERS,
    LZW_FILTERS,
    PRESERVED_FILTERS,
    InlineImage,
    decode_inline_samples,
    has_end_word,
    inline_clear_codes,
    resolve_named_inline,
    scan_inline_images,
)
from nvert.services.pdf.lzw import INLINE_MAX_CLEAR_CODES, encode_lzw
from nvert.services.pdf.native import NativeInvocation, NativePage, NativeSpan
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    PaintOperation,
    TransformPolicy,
)
from nvert.services.pdf.pixels import map_packed
from nvert.services.pdf.types import DocumentInventory, ObjectRef

_MAX_INLINE_ENCODED_BYTES: Final[int] = 4 * 1024 * 1024
_EIGHT_BITS: Final[int] = 8
_TIFF_PREDICTOR: Final[int] = 2
_PNG_ADAPTIVE: Final[int] = 15
_PNG_FIRST: Final[int] = 10


@dataclass(frozen=True, slots=True)
class InlineEdit:
    """Replace one native inline image data span."""

    page_index: int
    span_index: int
    replacement: bytes


@dataclass(frozen=True, slots=True)
class InlineFailure:
    """Identify an inline image that cannot be recolored safely."""

    page_index: int
    ref: ObjectRef
    offset: int
    message: str


@dataclass(frozen=True, slots=True)
class InlineEdits:
    """Collect inline pixel edits and unsupported uses."""

    edits: tuple[InlineEdit, ...]
    failures: tuple[InlineFailure, ...]


@final
@dataclass(slots=True)
class _PlanContext:
    inventory: DocumentInventory
    decoder: IndependentContentDecoder
    operation: PaintOperation
    max_lzw_clear_codes: int
    cache: dict[ObjectRef, dict[int, InlineImage]]


def _encode_filter(samples: bytes, filter_name: str, max_lzw_clear_codes: int) -> bytes:
    if filter_name in ("/AHx", "/ASCIIHexDecode"):
        return samples.hex().upper().encode("ascii") + b">"
    if filter_name in ("/A85", "/ASCII85Decode"):
        return base64.a85encode(samples) + b"~>"
    if filter_name in FLATE_FILTERS:
        return zlib.compress(samples)
    if filter_name in LZW_FILTERS:
        return encode_lzw(samples, max_clear_codes=max_lzw_clear_codes)
    output = bytearray()
    for offset in range(0, len(samples), 128):
        chunk = samples[offset : offset + 128]
        output.append(len(chunk) - 1)
        output.extend(chunk)
    output.append(128)
    return bytes(output)


def _encode_samples(samples: bytes, filters: tuple[str, ...], max_lzw_clear_codes: int) -> bytes:
    encoded = samples
    for filter_name in reversed(filters):
        encoded = _encode_filter(encoded, filter_name, max_lzw_clear_codes)
        if len(encoded) > _MAX_INLINE_ENCODED_BYTES:
            raise ValueError("inline image encoded data exceeds the qualified limit")
    return encoded


def _predict_samples(samples: bytes, image: InlineImage) -> bytes:
    predictor = image.predictor
    if predictor is None:
        raise ValueError("inline image DecodeParms recoloring is unsupported")
    if predictor == 1:
        return samples
    row_width = (image.width * image.channels * image.bits + 7) // 8
    if predictor == _TIFF_PREDICTOR:
        output = bytearray(samples)
        for row in range(0, len(samples), row_width):
            for offset in range(image.channels, row_width):
                index = row + offset
                output[index] = (samples[index] - samples[index - image.channels]) & 255
        return bytes(output)
    filter_byte = predictor - _PNG_FIRST if predictor < _PNG_ADAPTIVE else 0
    bytes_per_pixel = max(1, (image.channels * image.bits + 7) // 8)
    output = bytearray()
    previous = bytes(row_width)
    for row in range(0, len(samples), row_width):
        current = samples[row : row + row_width]
        output.append(filter_byte)
        for offset, value in enumerate(current):
            left = current[offset - bytes_per_pixel] if offset >= bytes_per_pixel else 0
            above = previous[offset]
            upper_left = previous[offset - bytes_per_pixel] if offset >= bytes_per_pixel else 0
            output.append((value - _png_prediction(filter_byte, left, above, upper_left)) & 255)
        previous = current
    return bytes(output)


def _recolor_indexed_inline(image: InlineImage, samples: bytes, operation: PaintOperation) -> bytes:
    if image.palette is None or image.decode_present:
        raise ValueError("inline Indexed palette or Decode is unsupported")
    palette = _IndexedPalette(*image.palette)
    if image.bits == _EIGHT_BITS:
        return _recolor_indices(samples, palette, operation)
    max_index = (1 << image.bits) - 1

    def remap(code: int) -> int:
        target = _recolor_indices(bytes((code,)), palette, operation)[0]
        if target > max_index:
            raise ValueError("inline Indexed target exceeds image bit depth")
        return target

    return map_packed(samples, image.bits, image.width, remap)


def _updated_inline_samples(image: InlineImage, samples: bytes, operation: PaintOperation) -> bytes:
    if image.family == "Indexed":
        return _recolor_indexed_inline(image, samples, operation)
    if image.family not in ("DeviceGray", "DeviceRGB"):
        raise ValueError("inline image color space recoloring is unsupported")
    if image.bits != _EIGHT_BITS:
        return recolor_packed_gray(
            samples, image.bits, image.width, operation, image.decode_reversals or ()
        )
    return recolor_samples(samples, image.family, operation, image.decode_reversals or ())


def recolor_inline_samples(
    image: InlineImage,
    operation: PaintOperation,
    *,
    max_lzw_clear_codes: int = INLINE_MAX_CLEAR_CODES,
) -> bytes:
    """Apply a color operation to every qualified inline pixel."""
    if image.family not in ("DeviceGray", "DeviceRGB", "Indexed"):
        raise ValueError("inline image color space recoloring is unsupported")
    if any(name in DCT_FILTERS | PRESERVED_FILTERS for name in image.filters):
        raise ValueError("inline compressed image recoloring is unsupported")
    samples = decode_inline_samples(image, max_lzw_clear_codes=max_lzw_clear_codes)
    if image.decode_reversals is None:
        raise ValueError("inline image Decode recoloring is unsupported")
    updated = _updated_inline_samples(image, samples, operation)
    if updated == samples:
        return image.data
    try:
        encoded = _encode_samples(
            _predict_samples(updated, image), image.filters, max_lzw_clear_codes
        )
    except InspectionError as error:
        raise ValueError("inline image LZW encoding exceeds the clear-code limit") from error
    if has_end_word(encoded) and not has_end_word(image.data):
        raise ValueError("recolored inline image data contains an EI word")
    return encoded


def _scan_page(page_index: int, context: _PlanContext) -> None:
    # A page's content is the concatenation of its streams, which may split composite operands.
    refs = context.inventory.page_contents[page_index].streams
    parts = [context.decoder.decode_stream(ref) for ref in refs]
    starts, start = [], 0
    for part in parts:
        starts.append(start)
        start += len(part) + 1
    for ref in refs:
        context.cache.setdefault(ref, {})
    images = scan_inline_images(b"\n".join(parts), max_lzw_clear_codes=context.max_lzw_clear_codes)
    for image in images:
        # Native scanning rejects images split across streams, so each lies within one stream.
        index = bisect_right(starts, image.offset) - 1
        context.cache[refs[index]][image.offset - starts[index]] = image


def _replacement(
    page_index: int,
    invocation: NativeInvocation,
    span: NativeSpan,
    context: _PlanContext,
) -> bytes:
    ref = ObjectRef(span.object_number, span.generation)
    if ref not in context.cache:
        if ref in context.inventory.page_contents[page_index].streams:
            _scan_page(page_index, context)
        else:
            context.cache[ref] = {
                image.offset: image
                for image in scan_inline_images(
                    context.decoder.decode_stream(ref),
                    max_lzw_clear_codes=context.max_lzw_clear_codes,
                )
            }
    image = context.cache[ref][span.offset]
    if image.data != span.raw:
        raise ValueError("inline image parsers disagree on pixel bytes")
    if image.family == "Named":
        if image.resource_name is None:
            raise ValueError("named inline image has no resource name")
        owner = (
            ObjectRef(invocation.object_number, invocation.generation)
            if invocation.kind == "form"
            else context.inventory.page_resources[page_index].owner
        )
        image = resolve_named_inline(image, _color_resource(owner, image.resource_name, context))
    if image.stencil:
        return span.raw
    if image.params_present and image.predictor is None:
        raise ValueError("inline image DecodeParms recoloring is unsupported")
    return recolor_inline_samples(
        image, context.operation, max_lzw_clear_codes=context.max_lzw_clear_codes
    )


def _color_resource(owner: ObjectRef | None, name: str, context: _PlanContext) -> PdfObject:
    if owner is None:
        raise ValueError("inline image has no page color resources")
    source = IndirectObject(owner.number, owner.generation, context.decoder.reader).get_object()
    if not isinstance(source, DictionaryObject):
        raise ValueError("inline image resource owner is invalid")
    resources = resolved_get(source, "/Resources")
    colors = (
        resolved_get(resources, "/ColorSpace") if isinstance(resources, DictionaryObject) else None
    )
    value = resolved_get(colors, name) if isinstance(colors, DictionaryObject) else None
    if not isinstance(value, PdfObject):
        raise ValueError("inline image color space resource is missing")
    return value


def _remapped(page: NativePage, index: int, context: _PlanContext) -> bool:
    bindings = context.inventory.page_resources[page.page_index].bindings
    resources = {item.stream: item for item in context.inventory.resource_streams}
    ancestor = index
    while ancestor:
        owner = page.invocations[ancestor]
        resource = resources.get(ObjectRef(owner.object_number, owner.generation))
        if resource is not None and resource.resources_present:
            bindings = resource.bindings
            break
        ancestor = owner.parent
    return context.inventory.catalog_features.output_intents or any(
        binding.category == "/ColorSpace" and binding.name in ("/DefaultGray", "/DefaultRGB")
        for binding in bindings
    )


def _plan_invocation(
    page: NativePage, index: int, invocation: NativeInvocation, context: _PlanContext
) -> InlineEdits:
    edits = []
    failures = []
    images = [item for item in page.images if item.object_number == 0 and item.invocation == index]
    data_spans = [
        (span_index, span)
        for span_index in range(invocation.first_span, invocation.end_span)
        if (span := page.spans[span_index]).kind == "inline_image"
    ]
    if len(images) != len(data_spans):
        return InlineEdits(
            (),
            (
                InlineFailure(
                    page.page_index,
                    ObjectRef(invocation.object_number, invocation.generation),
                    0,
                    "native inline image uses differ from data spans",
                ),
            ),
        )
    remapped = _remapped(page, index, context)
    for item, (span_index, span) in zip(images, data_spans, strict=True):
        ref = ObjectRef(span.object_number, span.generation)
        try:
            if index and (invocation.kind != "form" or invocation.protected):
                raise ValueError("inline image in a protected or non-Form stream is unsupported")
            if remapped:
                raise ValueError("inline image device color may be remapped by a profile")
            if span_index <= item.operator_span:
                raise ValueError("inline image data precedes its operator")
            replacement = _replacement(page.page_index, invocation, span, context)
        except (KeyError, ValueError, PdfReadError) as error:
            failures.append(InlineFailure(page.page_index, ref, span.offset, str(error)))
            continue
        if replacement != span.raw:
            edits.append(InlineEdit(page.page_index, span_index, replacement))
    return InlineEdits(tuple(edits), tuple(failures))


def _plan_page(page: NativePage, context: _PlanContext) -> InlineEdits:
    planned = [
        _plan_invocation(page, index, invocation, context)
        for index, invocation in enumerate(page.invocations)
    ]
    return InlineEdits(
        tuple(edit for result in planned for edit in result.edits),
        tuple(failure for result in planned for failure in result.failures),
    )


def plan_inline_images(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> InlineEdits:
    """Plan direct page inline pixel patches through native data spans."""
    if policy.images == "skip" or isinstance(operation, Background):
        return InlineEdits((), ())
    context = _PlanContext(
        inventory,
        decoder,
        operation,
        inline_clear_codes(policy.inspection.max_lzw_clear_codes),
        {},
    )
    planned = [_plan_page(page, context) for page in pages]
    return InlineEdits(
        tuple(edit for result in planned for edit in result.edits),
        tuple(failure for result in planned for failure in result.failures),
    )
