import base64
import zlib
from dataclasses import dataclass
from io import BytesIO

from pypdf.errors import PdfReadError
from pypdf.generic import ArrayObject, NameObject, NumberObject, PdfObject, read_object

from nvert.services.pdf_v2.colors import RGB8, ColorFamily, ColorValue, quantize
from nvert.services.pdf_v2.decode import (
    IndependentContentDecoder,
    _decode_plain_filter,
    _strict_flate,
)
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.lzw import decode_lzw, encode_lzw, inline_lzw_length
from nvert.services.pdf_v2.native import NativeInvocation, NativePage
from nvert.services.pdf_v2.operations import (
    Background,
    ColorOperation,
    PaintOperation,
    TransformPolicy,
)
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef

_WHITESPACE = b"\x00\t\n\f\r "
_DELIMITERS = _WHITESPACE + b"()<>[]{}/%"
_CHANNELS: dict[str, tuple[ColorFamily, int]] = {
    "/G": ("DeviceGray", 1),
    "/DeviceGray": ("DeviceGray", 1),
    "/RGB": ("DeviceRGB", 3),
    "/DeviceRGB": ("DeviceRGB", 3),
}
_PLAIN_FILTERS = frozenset(
    {"/AHx", "/ASCIIHexDecode", "/A85", "/ASCII85Decode", "/RL", "/RunLengthDecode"}
)
_FLATE_FILTERS = frozenset({"/Fl", "/FlateDecode"})
_LZW_FILTERS = frozenset({"/LZW", "/LZWDecode"})
_COMPRESSED_FILTERS = _FLATE_FILTERS | _LZW_FILTERS
_FILTER_CHAIN_LENGTH = 2
_MAX_INLINE_SAMPLES = 4 * 1024 * 1024
_DEFAULT_LZW_CLEAR_CODES = 1_024


@dataclass(frozen=True, slots=True)
class InlineImage:
    """Record one qualified inline image and its exact lexical envelope."""

    offset: int
    data: bytes
    header: bytes
    trailer: bytes
    family: ColorFamily
    channels: int
    filters: tuple[str, ...]
    samples: int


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


@dataclass(slots=True)
class _PlanContext:
    inventory: DocumentInventory
    decoder: IndependentContentDecoder
    operation: PaintOperation
    max_lzw_clear_codes: int
    cache: dict[ObjectRef, dict[int, InlineImage]]


def _skip_comment(stream: BytesIO) -> None:
    while stream.read(1) not in (b"", b"\r", b"\n"):
        pass


def _next_character(stream: BytesIO) -> bytes:
    while character := stream.read(1):
        if character == b"%":
            _skip_comment(stream)
        elif character[0] not in _WHITESPACE:
            return character
    return b""


def _word(stream: BytesIO, first: bytes) -> bytes:
    word = bytearray(first)
    while character := stream.read(1):
        if character[0] in _DELIMITERS:
            stream.seek(-1, 1)
            break
        word.extend(character)
    return bytes(word)


def _settings(stream: BytesIO) -> dict[str, PdfObject]:
    settings: dict[str, PdfObject] = {}
    while character := _next_character(stream):
        if character == b"I":
            if stream.read(1) != b"D" or stream.read(1) not in _WHITESPACE:
                raise ValueError("inline image has no ID separator")
            return settings
        stream.seek(-1, 1)
        key = read_object(stream, None)
        if not _next_character(stream):
            raise ValueError("inline image parameter has no value")
        stream.seek(-1, 1)
        value = read_object(stream, None)
        if not isinstance(key, NameObject) or str(key) in settings:
            raise ValueError("inline image parameters are invalid")
        settings[str(key)] = value
    raise ValueError("inline image has no ID")


def _filters(raw_filter: PdfObject | None) -> tuple[str, ...]:
    if raw_filter is None:
        return ()
    if isinstance(raw_filter, NameObject):
        name = str(raw_filter)
        if name not in _PLAIN_FILTERS | _COMPRESSED_FILTERS:
            raise ValueError("inline image filter is unsupported")
        return (name,)
    if isinstance(raw_filter, ArrayObject):
        if len(raw_filter) != _FILTER_CHAIN_LENGTH or not all(
            isinstance(item, NameObject) for item in raw_filter
        ):
            raise ValueError("inline image filter chain is unsupported")
        names = tuple(str(item) for item in raw_filter)
        if names[0] not in _PLAIN_FILTERS or names[1] not in _COMPRESSED_FILTERS:
            raise ValueError("inline image filter chain is unsupported")
        return names
    raise ValueError("inline image filter is unsupported")


def _format(settings: dict[str, PdfObject]) -> tuple[ColorFamily, int, int, tuple[str, ...]]:
    width = settings.get("/W", settings.get("/Width"))
    height = settings.get("/H", settings.get("/Height"))
    bits = settings.get("/BPC", settings.get("/BitsPerComponent"))
    space = settings.get("/CS", settings.get("/ColorSpace"))
    if (
        not isinstance(width, NumberObject)
        or not isinstance(height, NumberObject)
        or not isinstance(bits, NumberObject)
        or width <= 0
        or height <= 0
        or bits != 8  # noqa: PLR2004 - qualified image bit depth
        or not isinstance(space, NameObject)
        or set(settings)
        - {
            "/W",
            "/Width",
            "/H",
            "/Height",
            "/BPC",
            "/BitsPerComponent",
            "/CS",
            "/ColorSpace",
            "/F",
            "/Filter",
        }
        or ("/F" in settings and "/Filter" in settings)
    ):
        raise ValueError("inline image parameters are unsupported")
    selected = _CHANNELS.get(str(space))
    if selected is None:
        raise ValueError("inline image color space is unsupported")
    family, channels = selected
    samples = width * height * channels
    if samples > _MAX_INLINE_SAMPLES:
        raise ValueError("inline image sample count exceeds the qualified limit")
    return family, channels, samples, _filters(settings.get("/F", settings.get("/Filter")))


def _filtered_length(
    stream: BytesIO, decoded: bytes, filter_name: str, max_lzw_clear_codes: int
) -> int:
    start = stream.tell()
    if filter_name in ("/Fl", "/FlateDecode"):
        return _flate_length(decoded[start:])
    if filter_name in _LZW_FILTERS:
        try:
            return inline_lzw_length(decoded[start:], max_clear_codes=max_lzw_clear_codes)
        except InspectionError as error:
            raise ValueError("inline image LZW data is invalid") from error
    if filter_name in ("/AHx", "/ASCIIHexDecode"):
        end = decoded.find(b">", start)
        if end < 0:
            raise ValueError("inline image has no filter end marker")
        return end + 1 - start
    if filter_name in ("/A85", "/ASCII85Decode"):
        end = decoded.find(b"~>", start)
        if end < 0:
            raise ValueError("inline image has no filter end marker")
        return end + 2 - start
    return _run_length(stream)


def _run_length(stream: BytesIO) -> int:
    start = stream.tell()
    while control := stream.read(1):
        if control[0] == 128:  # noqa: PLR2004 - RunLength end marker
            return stream.tell() - start
        count = control[0] + 1 if control[0] < 128 else 1  # noqa: PLR2004
        if len(stream.read(count)) != count:
            break
    raise ValueError("inline image has no filter end marker")


def _flate_length(data: bytes) -> int:
    try:
        decoder = zlib.decompressobj()
        samples = decoder.decompress(data, _MAX_INLINE_SAMPLES + 1)
    except zlib.error as error:
        raise ValueError("inline image Flate data is invalid") from error
    if len(samples) > _MAX_INLINE_SAMPLES:
        raise ValueError("inline image Flate sample limit exceeded")
    if not decoder.eof:
        raise ValueError("inline image Flate stream is incomplete")
    return len(data) - len(decoder.unused_data)


def _image(stream: BytesIO, decoded: bytes, start: int, max_lzw_clear_codes: int) -> InlineImage:
    settings = _settings(stream)
    family, channels, samples, filters = _format(settings)
    offset = stream.tell()
    length = (
        _filtered_length(stream, decoded, filters[0], max_lzw_clear_codes) if filters else samples
    )
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length or stream.read(1) not in _WHITESPACE:
        raise ValueError("inline image data length differs")
    if _next_character(stream) != b"E" or stream.read(1) != b"I":
        raise ValueError("inline image has no EI")
    trailing = stream.read(1)
    if trailing and trailing[0] not in _DELIMITERS:
        raise ValueError("inline image EI is not delimited")
    if trailing:
        stream.seek(-1, 1)
    end = stream.tell()
    return InlineImage(
        offset,
        data,
        decoded[start:offset],
        decoded[offset + length : end],
        family,
        channels,
        filters,
        samples,
    )


def scan_inline_images(
    decoded: bytes, *, max_lzw_clear_codes: int = _DEFAULT_LZW_CLEAR_CODES
) -> tuple[InlineImage, ...]:
    """Find qualified inline images without native lexical records."""
    stream = BytesIO(decoded)
    images = []
    while token := stream.read(1):
        if token[0] in _WHITESPACE:
            continue
        if token == b"%":
            _skip_comment(stream)
            continue
        if token.isalpha() or token in (b"'", b'"'):
            start = stream.tell() - 1
            if _word(stream, token) == b"BI":
                images.append(_image(stream, decoded, start, max_lzw_clear_codes))
            continue
        stream.seek(-1, 1)
        read_object(stream, None)
    return tuple(images)


def _encode_filter(samples: bytes, filter_name: str, max_lzw_clear_codes: int) -> bytes:
    if filter_name in ("/AHx", "/ASCIIHexDecode"):
        return samples.hex().upper().encode("ascii") + b">"
    if filter_name in ("/A85", "/ASCII85Decode"):
        return base64.a85encode(samples) + b"~>"
    if filter_name in ("/Fl", "/FlateDecode"):
        return zlib.compress(samples)
    if filter_name in _LZW_FILTERS:
        return encode_lzw(samples, max_clear_codes=max_lzw_clear_codes)
    output = bytearray()
    for offset in range(0, len(samples), 128):
        chunk = samples[offset : offset + 128]
        output.append(len(chunk) - 1)
        output.extend(chunk)
    output.append(128)
    return bytes(output)


def _encode_samples(samples: bytes, filters: tuple[str, ...], max_lzw_clear_codes: int) -> bytes:
    if not filters:
        return samples
    if len(filters) == _FILTER_CHAIN_LENGTH:
        compressed = _encode_filter(samples, filters[1], max_lzw_clear_codes)
        return _encode_filter(compressed, filters[0], max_lzw_clear_codes)
    return _encode_filter(samples, filters[0], max_lzw_clear_codes)


def _decode_samples(image: InlineImage, max_lzw_clear_codes: int) -> bytes:
    if not image.filters:
        return image.data
    if len(image.filters) == _FILTER_CHAIN_LENGTH:
        intermediate = _decode_plain_filter(image.filters[0], image.data, 2 * _MAX_INLINE_SAMPLES)
        if image.filters[1] in _LZW_FILTERS:
            return decode_lzw(intermediate, image.samples, max_clear_codes=max_lzw_clear_codes)
        return _strict_flate(intermediate, image.samples)
    if image.filters[0] in _LZW_FILTERS:
        return decode_lzw(image.data, image.samples, max_clear_codes=max_lzw_clear_codes)
    if image.filters[0] in _FLATE_FILTERS:
        return _strict_flate(image.data, image.samples)
    return _decode_plain_filter(image.filters[0], image.data, image.samples)


def recolor_inline_samples(
    image: InlineImage,
    operation: PaintOperation,
    *,
    max_lzw_clear_codes: int = _DEFAULT_LZW_CLEAR_CODES,
) -> bytes:
    """Apply a color operation to every complete Gray or RGB pixel."""
    try:
        samples = _decode_samples(image, max_lzw_clear_codes)
    except InspectionError as error:
        raise ValueError("inline image filter data is invalid") from error
    if len(samples) != image.samples:
        raise ValueError("inline image decoded sample count differs")
    updated = bytearray()
    for offset in range(0, len(samples), image.channels):
        sample = samples[offset : offset + image.channels]
        rgb: RGB8 = (
            (sample[0], sample[0], sample[0])
            if image.channels == 1
            else (sample[0], sample[1], sample[2])
        )
        color = ColorValue.from_rgb8(rgb, image.family)
        target = operation.apply(color)
        if target.family != image.family:
            raise ValueError("inline image target changes its channel count")
        updated.extend(quantize(component) for component in target.components)
    try:
        return _encode_samples(bytes(updated), image.filters, max_lzw_clear_codes)
    except InspectionError as error:
        raise ValueError("inline image LZW encoding exceeds the clear-code limit") from error


def _replacement(ref: ObjectRef, offset: int, raw: bytes, context: _PlanContext) -> bytes:
    if ref not in context.cache:
        context.cache[ref] = {
            image.offset: image
            for image in scan_inline_images(
                context.decoder.decode_stream(ref), max_lzw_clear_codes=context.max_lzw_clear_codes
            )
        }
    image = context.cache[ref][offset]
    if image.data != raw:
        raise ValueError("inline image parsers disagree on pixel bytes")
    return recolor_inline_samples(
        image, context.operation, max_lzw_clear_codes=context.max_lzw_clear_codes
    )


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
            replacement = _replacement(ref, span.offset, span.raw, context)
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
    source: bytes,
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
        IndependentContentDecoder(source, inventory, policy=policy.inspection),
        operation,
        policy.inspection.max_lzw_clear_codes,
        {},
    )
    planned = [_plan_page(page, context) for page in pages]
    return InlineEdits(
        tuple(edit for result in planned for edit in result.edits),
        tuple(failure for result in planned for failure in result.failures),
    )
