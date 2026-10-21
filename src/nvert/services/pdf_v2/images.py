import hashlib
from dataclasses import dataclass

from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    NullObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, channel, quantize
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.native import NativeImage, NativePage
from nvert.services.pdf_v2.operations import Background, ColorOperation, TransformPolicy
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef, ObjectRevision

_BASE_FILTERS = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_ASCII_FILTERS = frozenset({"/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"})
_PLAIN_FILTERS = _ASCII_FILTERS | frozenset({"/RunLengthDecode", "/RL"})
_BITS_PER_SAMPLE = 8
_TIFF_PREDICTOR = 2
_PNG_PREDICTORS = range(10, 16)
_MAX_SAMPLE = 255
_CHAIN_LENGTH = 2
_INDEXED_SPACE_LENGTH = 4
_SIMPLE_SPACES: dict[str, ColorFamily] = {
    "/DeviceGray": "DeviceGray",
    "/DeviceRGB": "DeviceRGB",
}


@dataclass(frozen=True, slots=True)
class ImageFailure:
    """Identify an image use that cannot be safely recolored."""

    page_index: int
    ref: ObjectRef
    offset: int
    message: str


@dataclass(frozen=True, slots=True)
class ImageEdits:
    """Collect qualified image revisions and unsupported uses."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    recolored: int
    failures: tuple[ImageFailure, ...]


@dataclass(frozen=True, slots=True)
class _Context:
    inventory: DocumentInventory
    decoder: IndependentContentDecoder
    protected: set[ObjectRef]
    operation: ColorOperation


@dataclass(frozen=True, slots=True)
class _IndexedPalette:
    family: ColorFamily
    hival: int
    lookup: bytes


@dataclass(frozen=True, slots=True)
class _PackedImage:
    bits: int
    width: int
    height: int
    palette: _IndexedPalette | None = None


def _stencil(stream: StreamObject) -> bool:
    mask = stream.get("/ImageMask")
    # pypdf's BooleanObject is truthy even when false; compare its value.
    return isinstance(mask, BooleanObject) and mask.value is True


def _sampled(stream: StreamObject) -> bool:
    """Report whether an image has no ImageMask entry or an explicit false one."""
    mask = stream.get("/ImageMask")
    return mask is None or (isinstance(mask, BooleanObject) and mask.value is False)


def _indexed_palette(raw: object, decoder: IndependentContentDecoder) -> _IndexedPalette | None:
    if (
        not isinstance(raw, ArrayObject)
        or len(raw) != _INDEXED_SPACE_LENGTH
        or str(raw[0]) != "/Indexed"
    ):
        return None
    family = _SIMPLE_SPACES.get(str(raw[1]))
    hival = raw[2]
    lookup = raw[3]
    data: bytes | None
    if isinstance(lookup, IndirectObject):
        value = lookup.get_object()
        if not isinstance(value, StreamObject):
            raise ValueError("indexed image indirect lookup must be a stream")
        data = decoder.decode_stream(ObjectRef(lookup.idnum, lookup.generation))
    else:
        data = (
            bytes(lookup)
            if isinstance(lookup, ByteStringObject)
            else lookup.original_bytes
            if isinstance(lookup, TextStringObject)
            else None
        )
    if (
        family is None
        or not isinstance(hival, int)
        or isinstance(hival, bool)
        or not 0 <= hival <= 255  # noqa: PLR2004 - the largest 8-bit index
        or data is None
        or len(data) != (hival + 1) * (1 if family == "DeviceGray" else 3)
    ):
        raise ValueError("indexed image palette is not qualified")
    return _IndexedPalette(family, hival, data)


def _integer_parameter_is(value: DictionaryObject, name: str, default: int, expected: int) -> bool:
    item = value.get(name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _flate_parameters(
    value: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = value.get("/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise ValueError("image predictor is not qualified")
    if predictor == 1:
        if any(
            str(key) not in ({"/Predictor", "/EarlyChange"} if lzw else {"/Predictor"})
            for key in value
        ):
            raise ValueError("image filter parameters are not qualified")
        return
    if predictor not in _PNG_PREDICTORS and not (
        bits == _BITS_PER_SAMPLE and predictor == _TIFF_PREDICTOR
    ):
        raise ValueError("image predictor is not qualified")
    if (
        any(str(key) not in allowed for key in value)
        or not _integer_parameter_is(value, "/Columns", 1, width)
        or not _integer_parameter_is(value, "/Colors", 1, channels)
        or not _integer_parameter_is(value, "/BitsPerComponent", _BITS_PER_SAMPLE, bits)
    ):
        raise ValueError("image predictor dimensions are not qualified")


def _filter_parameters(name: str, raw: object, width: int, channels: int, bits: int) -> None:
    value = raw.get_object() if isinstance(raw, IndirectObject) else raw
    if value is None or isinstance(value, NullObject):
        return
    if not isinstance(value, DictionaryObject):
        raise ValueError("image filter parameters are invalid")
    if name in _PLAIN_FILTERS and value:
        raise ValueError("plain image filter has parameters")
    if name in ("/LZWDecode", "/LZW"):
        if not _integer_parameter_is(value, "/EarlyChange", 1, 1):
            raise ValueError("LZW filter parameters are not qualified")
        _flate_parameters(value, width, channels, bits, lzw=True)
        return
    if name in _BASE_FILTERS:
        _flate_parameters(value, width, channels, bits)


def _qualified_filters(
    stream: StreamObject, width: int, channels: int, bits: int = _BITS_PER_SAMPLE
) -> None:
    raw = stream.get("/Filter")
    if raw is None:
        if "/DecodeParms" in stream:
            raise ValueError("unfiltered image has decoder parameters")
        return
    names = tuple(str(item) for item in raw) if isinstance(raw, ArrayObject) else (str(raw),)
    single = len(names) == 1 and names[0] in _BASE_FILTERS | _PLAIN_FILTERS
    chained = (
        len(names) == _CHAIN_LENGTH and names[0] in _PLAIN_FILTERS and names[1] in _BASE_FILTERS
    )
    if not (single or chained):
        raise ValueError("image filter chain is not qualified")
    parameters = stream.get("/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise ValueError("image filter parameters do not match the chain")
    for name, value in zip(names, values, strict=True):
        _filter_parameters(name, value, width, channels, bits)


def _shape(
    stream: StreamObject, decoder: IndependentContentDecoder
) -> tuple[ColorFamily | _IndexedPalette | _PackedImage, int]:
    if stream.get("/Subtype") != "/Image" or not _sampled(stream):
        raise ValueError("object is not a color image")
    space = stream.get("/ColorSpace")
    family = (
        _indexed_palette(space, decoder)
        if isinstance(space, ArrayObject)
        else _SIMPLE_SPACES.get(str(space))
    )
    bits = stream.get("/BitsPerComponent")
    if (
        family is None
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, 8)
    ):
        raise ValueError("image color space or bit depth is not qualified")
    if any(key in stream for key in ("/Matte", "/SMaskInData")):
        raise ValueError("image alpha or mask needs dedicated qualification")
    if any(key in stream for key in ("/Alternates", "/OPI")):
        raise ValueError("image has alternate or proxy versions")
    width, height = stream.get("/Width"), stream.get("/Height")
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
    ):
        raise ValueError("image dimensions are invalid")
    channels = 1 if isinstance(family, _IndexedPalette) or family == "DeviceGray" else 3
    if bits != _BITS_PER_SAMPLE:
        if family != "DeviceGray" and not isinstance(family, _IndexedPalette):
            raise ValueError("packed image color space is not qualified")
        _qualified_filters(stream, width, 1, bits)
        palette = family if isinstance(family, _IndexedPalette) else None
        return _PackedImage(bits, width, height, palette), ((width * bits + 7) // 8) * height
    _qualified_filters(stream, width, channels)
    return family, width * height * channels


def _decode_map(
    stream: StreamObject, *, indexed: bool, channels: int, max_index: int = _MAX_SAMPLE
) -> tuple[bool, ...]:
    if "/Decode" not in stream:
        return ()
    raw = stream.raw_get("/Decode")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise ValueError("image Decode mapping is not qualified")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in raw):
        raise ValueError("image Decode mapping has invalid bounds")
    if indexed:
        if tuple(raw) != (0, max_index):
            raise ValueError("indexed image Decode mapping is not qualified")
        return ()
    pairs = tuple((raw[index], raw[index + 1]) for index in range(0, len(raw), 2))
    if any(pair not in ((0, 1), (1, 0)) for pair in pairs):
        raise ValueError("image Decode mapping is not qualified")
    return tuple(pair == (1, 0) for pair in pairs)


def _soft_mask_decode(mask: StreamObject) -> None:
    try:
        _decode_map(mask, indexed=False, channels=1)
    except ValueError as error:
        raise ValueError("image soft mask Decode mapping is not qualified") from error


def _soft_mask(stream: StreamObject, decoder: IndependentContentDecoder, pixels: int) -> None:
    if "/SMask" not in stream:
        return
    raw = stream.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise ValueError("image soft mask must be indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise ValueError("image soft mask is not a stream")
    width = mask.get("/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise ValueError("image soft mask width is invalid")
    height = mask.get("/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise ValueError("image soft mask height is invalid")
    if (
        mask.get("/Subtype") != "/Image"
        or not _sampled(mask)
        or mask.get("/ColorSpace") != "/DeviceGray"
        or mask.get("/BitsPerComponent") != _BITS_PER_SAMPLE
        or mask.get("/Width") != stream.get("/Width")
        or height != stream.get("/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData"))
    ):
        raise ValueError("image soft mask format is not qualified")
    _soft_mask_decode(mask)
    _qualified_filters(mask, width, 1)
    decoded = decoder.decode_stream(ObjectRef(raw.idnum, raw.generation))
    if len(decoded) != pixels:
        raise ValueError("image soft mask sample count differs from its dimensions")


def _samples(
    stream: StreamObject, decoder: IndependentContentDecoder, ref: ObjectRef
) -> tuple[bytes, ColorFamily | _IndexedPalette | _PackedImage, tuple[bool, ...]]:
    """Decode a qualified image whose colors have device screen semantics."""
    family, expected = _shape(stream, decoder)
    channels = 3 if family == "DeviceRGB" else 1
    indexed = (
        family.palette is not None
        if isinstance(family, _PackedImage)
        else isinstance(family, _IndexedPalette)
    )
    max_index = (1 << family.bits) - 1 if isinstance(family, _PackedImage) else _MAX_SAMPLE
    reversals = _decode_map(stream, indexed=indexed, channels=channels, max_index=max_index)
    pixels = (
        family.width * family.height if isinstance(family, _PackedImage) else expected // channels
    )
    _soft_mask(stream, decoder, pixels)
    decoded = decoder.decode_stream(ref)
    if len(decoded) != expected:
        raise ValueError("image sample count differs from its dimensions")
    return decoded, family, reversals


def _recolor_packed(
    data: bytes, shape: _PackedImage, operation: ColorOperation, reversals: tuple[bool, ...]
) -> bytes:
    max_code = (1 << shape.bits) - 1
    step = _MAX_SAMPLE // max_code
    row_bytes = (shape.width * shape.bits + 7) // 8
    replacements: dict[int, int] = {}
    updated = bytearray(data)
    for row in range(len(data) // row_bytes):
        for column in range(shape.width):
            bit = column * shape.bits
            offset = row * row_bytes + bit // 8
            shift = 8 - shape.bits - bit % 8
            code = (data[offset] >> shift) & max_code
            if code not in replacements:
                if shape.palette is None:
                    target = recolor_samples(
                        bytes((code * step,)), "DeviceGray", operation, reversals
                    )[0]
                    if target % step:
                        raise ValueError("target color cannot be represented at image bit depth")
                    replacements[code] = target // step
                else:
                    target = _recolor_indices(bytes((code,)), shape.palette, operation)[0]
                    if target > max_code:
                        raise ValueError("target palette index exceeds image bit depth")
                    replacements[code] = target
            updated[offset] = (updated[offset] & ~(max_code << shift)) | (
                replacements[code] << shift
            )
    return bytes(updated)


def recolor_samples(
    data: bytes, family: ColorFamily, operation: ColorOperation, reversals: tuple[bool, ...] = ()
) -> bytes:
    """Apply one color operation to byte-aligned device image samples."""
    if isinstance(operation, Background):
        return data
    channels = 1 if family == "DeviceGray" else 3
    updated = bytearray()
    flags = reversals or (False,) * channels
    for offset in range(0, len(data), channels):
        source = ColorValue(
            family,
            tuple(
                channel(_MAX_SAMPLE - value if flags[index] else value)
                for index, value in enumerate(data[offset : offset + channels])
            ),
        )
        target = operation.apply(source)
        if target.family != family:
            raise ValueError("target color cannot be represented in the image color space")
        updated.extend(
            _MAX_SAMPLE - quantize(value) if flags[index] else quantize(value)
            for index, value in enumerate(target.components)
        )
    return bytes(updated)


def _recolor_indices(data: bytes, palette: _IndexedPalette, operation: ColorOperation) -> bytes:
    channels = 1 if palette.family == "DeviceGray" else 3
    entries = tuple(
        palette.lookup[offset : offset + channels]
        for offset in range(0, len(palette.lookup), channels)
    )
    replacements: dict[int, int] = {}
    for index in set(data):
        if index > palette.hival:
            raise ValueError("indexed image sample exceeds the palette")
        target = recolor_samples(entries[index], palette.family, operation)
        try:
            replacements[index] = entries.index(target)
        except ValueError as error:
            raise ValueError("indexed image palette lacks a target color") from error
    return bytes(replacements[index] for index in data)


def _color_key_ranges(
    stream: StreamObject, channels: int, max_code: int = _MAX_SAMPLE
) -> tuple[tuple[int, int], ...] | None:
    if "/Mask" not in stream:
        return None
    if "/SMask" in stream:
        raise ValueError("image has conflicting mask definitions")
    raw = stream.raw_get("/Mask")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise ValueError("image color key mask is not qualified")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= max_code
        for value in raw
    ):
        raise ValueError("image color key mask has invalid bounds")
    ranges = tuple((int(raw[index]), int(raw[index + 1])) for index in range(0, len(raw), 2))
    if any(low > high for low, high in ranges):
        raise ValueError("image color key mask has reversed bounds")
    return ranges


def _preserve_color_key(stream: StreamObject, before: bytes, after: bytes, channels: int) -> None:
    ranges = _color_key_ranges(stream, channels)
    if ranges is None:
        return
    for offset in range(0, len(before), channels):
        masked_before = all(
            low <= before[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        masked_after = all(
            low <= after[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        if masked_before != masked_after:
            raise ValueError("image color key transparency would change")


def _preserve_packed_color_key(
    stream: StreamObject, before: bytes, after: bytes, shape: _PackedImage
) -> None:
    ranges = _color_key_ranges(stream, 1, (1 << shape.bits) - 1)
    if ranges is None:
        return
    low, high = ranges[0]
    row_bytes = (shape.width * shape.bits + 7) // 8
    mask = (1 << shape.bits) - 1
    for row in range(shape.height):
        for column in range(shape.width):
            bit = column * shape.bits
            offset = row * row_bytes + bit // 8
            shift = 8 - shape.bits - bit % 8
            source = (before[offset] >> shift) & mask
            target = (after[offset] >> shift) & mask
            if (low <= source <= high) != (low <= target <= high):
                raise ValueError("image color key transparency would change")


def _mask_roles(decoder: IndependentContentDecoder, inventory: DocumentInventory) -> set[ObjectRef]:
    roles: set[ObjectRef] = set()
    for ref in inventory.reachable_refs:
        value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
        if not isinstance(value, StreamObject):
            continue
        for key in ("/Mask", "/SMask"):
            mask = value.raw_get(key) if key in value else None
            if isinstance(mask, IndirectObject):
                roles.add(ObjectRef(mask.idnum, mask.generation))
    return roles


def _updated_image_samples(
    stream: StreamObject,
    decoded: bytes,
    family: ColorFamily | _IndexedPalette | _PackedImage,
    operation: ColorOperation,
    reversals: tuple[bool, ...],
) -> bytes:
    if isinstance(family, _PackedImage):
        updated = _recolor_packed(decoded, family, operation, reversals)
        _preserve_packed_color_key(stream, decoded, updated, family)
        return updated
    if isinstance(family, _IndexedPalette):
        updated = _recolor_indices(decoded, family, operation)
    else:
        updated = recolor_samples(decoded, family, operation, reversals)
    channels = 1 if isinstance(family, _IndexedPalette) or family == "DeviceGray" else 3
    _preserve_color_key(stream, decoded, updated, channels)
    return updated


def _recolor_use(
    image: NativeImage,
    page: NativePage,
    context: _Context,
) -> ObjectRevision | None:
    ref = ObjectRef(image.object_number, image.generation)
    resources = context.inventory.page_resources[page.page_index].bindings
    binding = next(
        (
            item.target
            for item in resources
            if item.category == "/XObject" and item.name == image.resource.decode("latin-1")
        ),
        None,
    )
    if image.invocation != 0 or binding != ref:
        raise ValueError("image use is not an isolated page resource")
    if ref in context.protected or any(invocation.protected for invocation in page.invocations):
        raise ValueError("image has a protected or shared resource role")
    if context.inventory.catalog_features.output_intents or any(
        item.category == "/ColorSpace" and item.name in ("/DefaultGray", "/DefaultRGB")
        for item in resources
    ):
        raise ValueError("image device color may be remapped by a profile")
    value = IndirectObject(ref.number, ref.generation, context.decoder.reader).get_object()
    if not isinstance(value, StreamObject):
        raise ValueError("image reference does not name a stream")
    if _stencil(value):
        # A stencil mask paints the current fill color, which content edits already handle.
        return None
    decoded, family, reversals = _samples(value, context.decoder, ref)
    updated = _updated_image_samples(value, decoded, family, context.operation, reversals)
    if updated == decoded:
        return None
    return ObjectRevision(ref, (), hashlib.sha256(decoded).hexdigest(), updated)


def plan_images(
    source: bytes,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> ImageEdits:
    """Plan a conservative lossless subset of Image XObject color edits."""
    if policy.images == "skip" or isinstance(operation, Background):
        return ImageEdits((), (), 0, ())
    decoder = IndependentContentDecoder(source, inventory, policy=policy.inspection)
    protected = _mask_roles(decoder, inventory)
    protected.update(
        binding.target
        for resource in inventory.resource_streams
        for binding in resource.bindings
        if binding.category == "/XObject" and binding.target is not None
    )
    context = _Context(inventory, decoder, protected, operation)
    revised: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[ImageFailure] = []
    for page in pages:
        for image in page.images:
            span = page.spans[image.operator_span]
            if image.object_number == 0:
                continue
            ref = ObjectRef(image.object_number, image.generation)
            try:
                revision = _recolor_use(image, page, context)
            except (InspectionError, ValueError) as error:
                failures.append(ImageFailure(page.page_index, ref, span.offset, str(error)))
                continue
            if revision is not None:
                revised[ref] = revision
                affected.add(page.page_index)
    return ImageEdits(
        tuple(
            revised[ref] for ref in sorted(revised, key=lambda item: (item.number, item.generation))
        ),
        tuple(sorted(affected)),
        len(revised),
        tuple(failures),
    )
