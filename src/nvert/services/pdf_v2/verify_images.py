from dataclasses import dataclass
from decimal import Decimal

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

from nvert.services.pdf_v2.colors import ColorFamily
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.operations import Background, PaintOperation
from nvert.services.pdf_v2.pixels import color_key_preserved, map_packed, unpack_codes
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import (
    DocumentInventory,
    ObjectRef,
)
from nvert.services.pdf_v2.verify_common import (
    PaintColor,
    expected_color,
    fail,
    quantize8,
    stencil_mask,
)

_MAX_CODE = 255
_IMAGE_BITS = 8
_TIFF_PREDICTOR = 2
_PNG_PREDICTORS = range(10, 16)
_INDEXED_SPACE_LENGTH = 4
_IMAGE_CHAIN_LENGTH = 2
_IMAGE_BASE_FILTERS = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_IMAGE_PLAIN_FILTERS = frozenset(
    {"/RunLengthDecode", "/RL", "/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"}
)
_IMAGE_DCT_FILTERS = frozenset({"/DCTDecode", "/DCT"})


def is_image_revision(decoder: IndependentContentDecoder, ref: ObjectRef) -> bool:
    """Report whether a revised object is an Image XObject."""
    value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    return isinstance(value, StreamObject) and value.get("/Subtype") == "/Image"


def _image_integer_parameter_is(
    entry: DictionaryObject, name: str, default: int, expected: int
) -> bool:
    item = entry.get(name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _check_flate_image_parameters(
    entry: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = entry.get("/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise fail("revised image predictor is unqualified")
    if predictor == 1:
        if any(
            str(key) not in ({"/Predictor", "/EarlyChange"} if lzw else {"/Predictor"})
            for key in entry
        ):
            raise fail("revised image filter parameters are unqualified")
        return
    if predictor not in _PNG_PREDICTORS and not (
        bits == _IMAGE_BITS and predictor == _TIFF_PREDICTOR
    ):
        raise fail("revised image predictor is unqualified")
    if (
        any(str(key) not in allowed for key in entry)
        or not _image_integer_parameter_is(entry, "/Columns", 1, width)
        or not _image_integer_parameter_is(entry, "/Colors", 1, channels)
        or not _image_integer_parameter_is(entry, "/BitsPerComponent", _IMAGE_BITS, bits)
    ):
        raise fail("revised image predictor dimensions are unqualified")


def _check_image_filter_parameters(
    name: str, raw: object, width: int, channels: int, bits: int
) -> None:
    entry = raw.get_object() if isinstance(raw, IndirectObject) else raw
    if entry is None or isinstance(entry, NullObject):
        return
    if not isinstance(entry, DictionaryObject):
        raise fail("revised image filter parameters are invalid")
    if name in _IMAGE_DCT_FILTERS:
        _check_dct_parameters(entry)
        return
    if name in _IMAGE_PLAIN_FILTERS and entry:
        raise fail("revised plain image filter has parameters")
    if name in ("/LZWDecode", "/LZW"):
        if not _image_integer_parameter_is(entry, "/EarlyChange", 1, 1):
            raise fail("revised LZW parameters are unqualified")
        _check_flate_image_parameters(entry, width, channels, bits, lzw=True)
        return
    if name in _IMAGE_BASE_FILTERS:
        _check_flate_image_parameters(entry, width, channels, bits)


def _check_dct_parameters(entry: DictionaryObject) -> None:
    if set(entry) != {"/ColorTransform"} or entry.get("/ColorTransform") != 0:
        raise fail("revised JPEG parameters are unqualified")


def _qualified_image_filter(
    source: StreamObject,
    width: int,
    channels: int,
    bits: int = _IMAGE_BITS,
    *,
    jpeg_gray: bool = False,
) -> None:
    value = source.get("/Filter")
    if value is None:
        if "/DecodeParms" in source:
            raise fail("unfiltered image has decoder parameters")
        return
    names = tuple(str(item) for item in value) if isinstance(value, ArrayObject) else (str(value),)
    single = len(names) == 1 and (
        names[0] in _IMAGE_BASE_FILTERS | _IMAGE_PLAIN_FILTERS
        or (jpeg_gray and names[0] in _IMAGE_DCT_FILTERS)
    )
    chained = (
        len(names) == _IMAGE_CHAIN_LENGTH
        and names[0] in _IMAGE_PLAIN_FILTERS
        and names[1] in _IMAGE_BASE_FILTERS
    )
    if not (single or chained):
        raise fail("revised image has an unqualified filter chain")
    parameters = source.get("/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise fail("revised image filter parameters differ from the chain")
    for name, entry in zip(names, values, strict=True):
        _check_image_filter_parameters(name, entry, width, channels, bits)


def _image_palette(
    source: StreamObject, decoder: IndependentContentDecoder | None
) -> tuple[ColorFamily, int, bytes] | None:
    space = source.get("/ColorSpace")
    if (
        not isinstance(space, ArrayObject)
        or len(space) != _INDEXED_SPACE_LENGTH
        or str(space[0]) != "/Indexed"
    ):
        return None
    base = str(space[1])
    hival = space[2]
    lookup = space[3]
    data: bytes | None
    if isinstance(lookup, IndirectObject):
        value = lookup.get_object()
        if decoder is None or not isinstance(value, StreamObject):
            raise fail("revised indexed image has an unqualified indirect lookup")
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
        base not in ("/DeviceGray", "/DeviceRGB")
        or not isinstance(hival, int)
        or isinstance(hival, bool)
        or not 0 <= hival <= 255  # noqa: PLR2004 - the largest 8-bit index
        or data is None
        or len(data) != (hival + 1) * (1 if base == "/DeviceGray" else 3)
    ):
        raise fail("revised indexed image has an invalid palette")
    family: ColorFamily = "DeviceGray" if base == "/DeviceGray" else "DeviceRGB"
    return family, hival, data


def _image_format(
    source: StreamObject, decoder: IndependentContentDecoder | None = None
) -> tuple[ColorFamily, int, int, tuple[int, bytes] | None, tuple[int, int] | None]:
    space = source.get("/ColorSpace")
    palette = _image_palette(source, decoder) if isinstance(space, ArrayObject) else None
    family = str(space)
    bits = source.get("/BitsPerComponent")
    if (
        (palette is None and family not in ("/DeviceGray", "/DeviceRGB"))
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, 8)
    ):
        raise fail("revised image has an unqualified sample format")
    if any(key in source for key in ("/Matte", "/SMaskInData")):
        raise fail("revised image has an unqualified mask or Decode mapping")
    if any(key in source for key in ("/Alternates", "/OPI")):
        raise fail("revised image has alternate or proxy versions")
    channels = 1 if palette is not None or family == "/DeviceGray" else 3
    width, height = source.get("/Width"), source.get("/Height")
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
    ):
        raise fail("revised image has invalid dimensions")
    color_family: ColorFamily = (
        palette[0] if palette is not None else "DeviceGray" if channels == 1 else "DeviceRGB"
    )
    palette_data = (palette[1], palette[2]) if palette is not None else None
    if bits != _IMAGE_BITS:
        if family != "/DeviceGray" and palette is None:
            raise fail("revised packed image color space is unqualified")
        _qualified_image_filter(source, width, 1, bits)
        return color_family, 1, ((width * bits + 7) // 8) * height, palette_data, (bits, width)
    _qualified_image_filter(source, width, channels, jpeg_gray=family == "/DeviceGray")
    return color_family, channels, width * height * channels, palette_data, None


def _image_decode(
    source: StreamObject, *, indexed: bool, channels: int, max_index: int = _MAX_CODE
) -> tuple[bool, ...]:
    if "/Decode" not in source:
        return ()
    raw = source.raw_get("/Decode")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise fail("revised image Decode mapping is unqualified")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in raw):
        raise fail("revised image Decode mapping has invalid bounds")
    if indexed:
        if tuple(raw) != (0, max_index):
            raise fail("revised indexed image Decode mapping is unqualified")
        return ()
    pairs = tuple((raw[index], raw[index + 1]) for index in range(0, len(raw), 2))
    if any(pair not in ((0, 1), (1, 0)) for pair in pairs):
        raise fail("revised image Decode mapping is unqualified")
    return tuple(pair == (1, 0) for pair in pairs)


def _image_soft_mask(source: StreamObject) -> ObjectRef | None:
    if "/SMask" not in source:
        return None
    raw = source.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise fail("revised image soft mask is not indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise fail("revised image soft mask is not a stream")
    width = mask.get("/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise fail("revised image soft mask width is invalid")
    height = mask.get("/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise fail("revised image soft mask height is invalid")
    bits = mask.get("/BitsPerComponent")
    if (
        mask.get("/Subtype") != "/Image"
        or stencil_mask(mask)
        or mask.get("/ColorSpace") != "/DeviceGray"
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, _IMAGE_BITS, 16)
        or mask.get("/Width") != source.get("/Width")
        or height != source.get("/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData"))
    ):
        raise fail("revised image soft mask format is unqualified")
    _image_decode(mask, indexed=False, channels=1)
    _qualified_image_filter(mask, width, 1, bits)
    return ObjectRef(raw.idnum, raw.generation)


def _image_explicit_mask(source: StreamObject) -> ObjectRef | None:
    if "/Mask" not in source:
        return None
    raw = source.raw_get("/Mask")
    if isinstance(raw, ArrayObject):
        return None
    if "/SMask" in source or not isinstance(raw, IndirectObject):
        raise fail("revised image has conflicting or invalid masks")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise fail("revised image explicit mask is not a stream")
    marker = mask.get("/ImageMask")
    width, height = mask.get("/Width"), mask.get("/Height")
    if (
        mask.get("/Subtype") != "/Image"
        or not isinstance(marker, BooleanObject)
        or not marker.value
        or not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width != source.get("/Width")
        or height != source.get("/Height")
        or any(
            key in mask
            for key in (
                "/ColorSpace",
                "/BitsPerComponent",
                "/Mask",
                "/SMask",
                "/Matte",
                "/SMaskInData",
                "/Alternates",
                "/OPI",
            )
        )
    ):
        raise fail("revised image explicit mask format is unqualified")
    _image_decode(mask, indexed=False, channels=1)
    _qualified_image_filter(mask, width, 1, 1)
    return ObjectRef(raw.idnum, raw.generation)


def _expected_indexed_bytes(
    before: bytes, family: ColorFamily, hival: int, lookup: bytes, operation: PaintOperation
) -> bytes:
    channels = 1 if family == "DeviceGray" else 3
    entries = tuple(
        lookup[offset : offset + channels] for offset in range(0, len(lookup), channels)
    )
    replacements: dict[int, int] = {}
    for index in set(before):
        if index > hival:
            raise fail("indexed image sample exceeds the palette")
        target = expected_image_bytes(entries[index], family, operation)
        try:
            replacements[index] = entries.index(target)
        except ValueError as error:
            raise fail("indexed image palette lacks a target color") from error
    return bytes(replacements[index] for index in before)


def _expected_sample(
    values: tuple[int, ...], family: ColorFamily, operation: PaintOperation
) -> tuple[int, ...]:
    """Apply the verifier's own color model to one 8-bit device sample."""
    target = expected_color(
        PaintColor(family, tuple(Decimal(item) / _MAX_CODE for item in values)), operation
    )
    if target.family != family:
        raise fail("image color changed to another family")
    return tuple(quantize8(item) for item in target.components)


def expected_image_bytes(
    before: bytes,
    family: ColorFamily,
    operation: PaintOperation,
    reversals: tuple[bool, ...] = (),
) -> bytes:
    """Apply the verifier\'s color model to byte-aligned device samples."""
    channels = 1 if family == "DeviceGray" else 3
    flags = reversals or (False,) * channels
    targets: dict[bytes, bytes] = {}
    expected = bytearray()
    for offset in range(0, len(before), channels):
        sample = before[offset : offset + channels]
        if sample not in targets:
            shown = tuple(
                _MAX_CODE - item if flags[index] else item for index, item in enumerate(sample)
            )
            target = _expected_sample(shown, family, operation)
            targets[sample] = bytes(
                _MAX_CODE - item if flags[index] else item for index, item in enumerate(target)
            )
        expected.extend(targets[sample])
    return bytes(expected)


def expected_packed_bytes(
    before: bytes,
    packed: tuple[int, int],
    operation: PaintOperation,
    reversals: tuple[bool, ...],
    palette: tuple[ColorFamily, int, bytes] | None = None,
) -> bytes:
    """Apply the verifier\'s color model to packed Gray or palette samples."""
    bits, width = packed
    max_code = (1 << bits) - 1
    step = _MAX_CODE // max_code

    def replace(code: int) -> int:
        if palette is not None:
            target = _expected_indexed_bytes(bytes((code,)), *palette, operation)[0]
            if target > max_code:
                raise fail("revised packed image palette index exceeds bit depth")
            return target
        target = expected_image_bytes(bytes((code * step,)), "DeviceGray", operation, reversals)[0]
        if target % step:
            raise fail("revised packed image target is not representable")
        return target // step

    return map_packed(before, bits, width, replace)


def _expected_recolored_image(
    before: bytes,
    image_format: tuple[ColorFamily, tuple[int, bytes] | None, tuple[int, int] | None],
    operation: PaintOperation,
    reversals: tuple[bool, ...],
) -> bytes:
    family, palette, packed = image_format
    if packed is not None:
        indexed = (family, *palette) if palette is not None else None
        return expected_packed_bytes(before, packed, operation, reversals, indexed)
    if palette is not None:
        return _expected_indexed_bytes(before, family, *palette, operation)
    return expected_image_bytes(before, family, operation, reversals)


def _check_image_mask_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    mask_ref: ObjectRef,
    pixels: int,
) -> None:
    candidate = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(candidate, StreamObject) or _image_soft_mask(candidate) != mask_ref:
        raise fail("revised image soft mask reference differs")
    mask = IndirectObject(mask_ref.number, mask_ref.generation, decoders[0].reader).get_object()
    if not isinstance(mask, StreamObject):
        raise fail("revised image soft mask is not a stream")
    width, height, bits = mask.get("/Width"), mask.get("/Height"), mask.get("/BitsPerComponent")
    if not isinstance(width, int) or not isinstance(height, int) or not isinstance(bits, int):
        raise fail("revised image soft mask dimensions are invalid")
    mask_before, mask_after = (decoder.decode_stream(mask_ref) for decoder in decoders)
    if width * height != pixels or len(mask_before) != ((width * bits + 7) // 8) * height:
        raise fail("revised image soft mask sample count differs")
    if mask_after != mask_before:
        raise fail("revised image soft mask pixels differ")


def _check_explicit_mask_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    mask_ref: ObjectRef,
    pixels: int,
) -> None:
    candidate = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(candidate, StreamObject) or _image_explicit_mask(candidate) != mask_ref:
        raise fail("revised image explicit mask reference differs")
    mask = IndirectObject(mask_ref.number, mask_ref.generation, decoders[0].reader).get_object()
    if not isinstance(mask, StreamObject):
        raise fail("revised image explicit mask is not a stream")
    width, height = mask.get("/Width"), mask.get("/Height")
    if not isinstance(width, int) or not isinstance(height, int):
        raise fail("revised image explicit mask dimensions are invalid")
    before, after = (decoder.decode_stream(mask_ref) for decoder in decoders)
    if width * height != pixels or len(before) != ((width + 7) // 8) * height:
        raise fail("revised image explicit mask sample count differs")
    if after != before:
        raise fail("revised image explicit mask pixels differ")


def _image_color_key(
    source: StreamObject, channels: int, max_code: int = _MAX_CODE
) -> tuple[tuple[int, int], ...] | None:
    if "/Mask" not in source:
        return None
    if "/SMask" in source:
        raise fail("revised image has conflicting masks")
    raw = source.raw_get("/Mask")
    if isinstance(raw, IndirectObject):
        return None
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise fail("revised image color key mask is unqualified")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= max_code
        for value in raw
    ):
        raise fail("revised image color key mask has invalid bounds")
    ranges = tuple((int(raw[index]), int(raw[index + 1])) for index in range(0, len(raw), 2))
    if any(low > high for low, high in ranges):
        raise fail("revised image color key mask has reversed bounds")
    return ranges


def _check_image_color_key(
    source: StreamObject, before: bytes, after: bytes, channels: int
) -> None:
    ranges = _image_color_key(source, channels)
    if ranges is not None and not color_key_preserved(before, after, channels, ranges):
        raise fail("revised image color key transparency differs")


def _check_packed_image_color_key(
    source: StreamObject, before: bytes, after: bytes, packed: tuple[int, int]
) -> None:
    bits, width = packed
    ranges = _image_color_key(source, 1, (1 << bits) - 1)
    if ranges is not None and not color_key_preserved(
        unpack_codes(before, bits, width), unpack_codes(after, bits, width), 1, ranges
    ):
        raise fail("revised image color key transparency differs")


@dataclass(frozen=True, slots=True)
class _ImageExpectation:
    source: StreamObject
    before: bytes
    expected: bytes
    channels: int
    packed: tuple[int, int] | None


def _image_expectation(
    decoder: IndependentContentDecoder, ref: ObjectRef, operation: PaintOperation
) -> _ImageExpectation:
    """Decode a qualified source image and apply the operation to its samples."""
    source = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    if not isinstance(source, StreamObject):
        raise fail("image is not a stream")
    family, channels, expected_count, palette, packed = _image_format(source, decoder)
    max_index = (1 << packed[0]) - 1 if packed is not None else _MAX_CODE
    reversals = _image_decode(
        source, indexed=palette is not None, channels=channels, max_index=max_index
    )
    before = decoder.decode_stream(ref)
    if len(before) != expected_count:
        raise fail("image sample count differs from its dimensions")
    expected = _expected_recolored_image(before, (family, palette, packed), operation, reversals)
    return _ImageExpectation(source, before, expected, channels, packed)


def _check_image_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
) -> None:
    """Check an image's decoded samples against the requested color operation."""
    image = _image_expectation(decoders[0], ref, operation)
    mask_ref = _image_soft_mask(image.source)
    explicit_ref = _image_explicit_mask(image.source)
    after = decoders[1].decode_stream(ref)
    if after != image.expected:
        raise fail("revised image pixels differ from the requested operation")
    if image.packed is None:
        _check_image_color_key(image.source, image.before, after, image.channels)
        pixels = len(image.before) // image.channels
    else:
        _check_packed_image_color_key(image.source, image.before, after, image.packed)
        bits, width = image.packed
        pixels = width * (len(image.before) // ((width * bits + 7) // 8))
    if mask_ref is not None:
        _check_image_mask_pixels(decoders, ref, mask_ref, pixels)
    if explicit_ref is not None:
        _check_explicit_mask_pixels(decoders, ref, explicit_ref, pixels)


def check_image_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
    refs: set[ObjectRef],
    uses: tuple[set[ObjectRef], set[ObjectRef]],
) -> None:
    """Check revised image pixels and that every unrevised page image needs no change."""
    image_uses, protected_images = uses
    if refs & protected_images or not refs <= image_uses:
        raise fail("revised image has no unprotected page use")
    if refs and inventory.catalog_features.output_intents:
        raise fail("revised image may be remapped by an output intent")
    operation = _image_operation(plan, refs)
    if operation is None:
        return
    for ref in refs:
        _check_image_pixels(decoders, ref, operation)
    for ref in image_uses - refs - protected_images:
        _check_unrevised_image(decoders[0], ref, operation)


def _image_operation(plan: TransformPlan, refs: set[ObjectRef]) -> PaintOperation | None:
    """Return the operation that page images follow, or None when they must stay unchanged."""
    if plan.images != "recolor":
        if refs:
            raise fail("image data changed under skip policy")
        return None
    if isinstance(plan.operation, Background):
        if refs:
            raise fail("background operation revised image pixels")
        return None
    return plan.operation


def _check_unrevised_image(
    decoder: IndependentContentDecoder, ref: ObjectRef, operation: PaintOperation
) -> None:
    """Require that the operation leaves an unrevised page image's samples unchanged."""
    value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    if isinstance(value, StreamObject) and stencil_mask(value):
        return
    image = _image_expectation(decoder, ref, operation)
    if image.expected != image.before:
        raise fail("page image was not recolored")
