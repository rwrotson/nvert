from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final, final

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

from nvert.services.pdf.colors import ColorFamily
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.operations import Background, Invert, PaintOperation, SetColor
from nvert.services.pdf.pixels import color_key_preserved, map_packed, unpack_codes
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.profiles import SCREEN_TOLERANCE, ScreenTable
from nvert.services.pdf.resolve import SpaceBuilder
from nvert.services.pdf.spaces import CieSpace, CieSpec, SpaceError, build_base_space
from nvert.services.pdf.types import (
    DocumentInventory,
    ObjectRef,
)
from nvert.services.pdf.verify_common import (
    PaintColor,
    expected_color,
    fail,
    quantize8,
    stencil_mask,
)

_MAX_CODE: Final[int] = 255
_WIDE_MAX: Final[int] = 65_535
_IMAGE_BITS: Final[int] = 8
_WIDE_MASK_BITS: Final[int] = 16
_DECODE_PAIR_TOLERANCE: Final[float] = 0.00000001
_TIFF_PREDICTOR: Final[int] = 2
_PNG_PREDICTORS: Final[range] = range(10, 16)
_INDEXED_SPACE_LENGTH: Final[int] = 4
_IMAGE_CHAIN_LENGTH: Final[int] = 2
_IMAGE_BASE_FILTERS: Final[frozenset[str]] = frozenset(
    {"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"}
)
_IMAGE_PLAIN_FILTERS: Final[frozenset[str]] = frozenset(
    {"/RunLengthDecode", "/RL", "/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"}
)
_IMAGE_DCT_FILTERS: Final[frozenset[str]] = frozenset({"/DCTDecode", "/DCT"})


def is_image_revision(decoder: IndependentContentDecoder, ref: ObjectRef) -> bool:
    """Report whether a revised object is an Image XObject."""
    value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    return isinstance(value, StreamObject) and resolved_get(value, "/Subtype") == "/Image"


def _image_integer_parameter_is(
    entry: DictionaryObject, name: str, default: int, expected: int
) -> bool:
    item = resolved_get(entry, name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _check_flate_image_parameters(
    entry: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = resolved_get(entry, "/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise fail("revised image predictor is unqualified")
    if predictor == 1:
        if (
            any(str(key) not in allowed for key in entry)
            or not _image_integer_parameter_is(entry, "/Columns", width, width)
            or not _image_integer_parameter_is(entry, "/Colors", channels, channels)
            or not _image_integer_parameter_is(entry, "/BitsPerComponent", bits, bits)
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
    if entry and (set(entry) != {"/ColorTransform"} or resolved_get(entry, "/ColorTransform") != 0):
        raise fail("revised JPEG parameters are unqualified")


def _qualified_image_filter(
    source: StreamObject,
    width: int,
    channels: int,
    bits: int = _IMAGE_BITS,
    *,
    jpeg_gray: bool = False,
) -> None:
    value = resolved_get(source, "/Filter")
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
        and (names[1] in _IMAGE_BASE_FILTERS or (jpeg_gray and names[1] in _IMAGE_DCT_FILTERS))
    )
    if not (single or chained):
        raise fail("revised image has an unqualified filter chain")
    parameters = resolved_get(source, "/DecodeParms")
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
    space = resolved_get(source, "/ColorSpace")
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
    space = resolved_get(source, "/ColorSpace")
    palette = _image_palette(source, decoder) if isinstance(space, ArrayObject) else None
    family = str(space)
    bits = resolved_get(source, "/BitsPerComponent")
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
    width, height = resolved_get(source, "/Width"), resolved_get(source, "/Height")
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


def _check_matte_metadata(
    source: StreamObject, mask: StreamObject, reversals: tuple[bool, ...]
) -> None:
    if "/Matte" in mask:
        channels = (
            1
            if resolved_get(source, "/ColorSpace") == "/DeviceGray"
            else 3
            if resolved_get(source, "/ColorSpace") == "/DeviceRGB"
            else 0
        )
        matte = mask.raw_get("/Matte")
        if (
            not isinstance(matte, ArrayObject)
            or len(matte) != channels
            or not channels
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not 0 <= value <= 1
                for value in matte
            )
            or any(reversals)
        ):
            raise fail("revised image soft mask Matte is unqualified")


def _image_soft_mask(source: StreamObject) -> ObjectRef | None:
    if "/SMask" not in source:
        return None
    raw = source.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise fail("revised image soft mask is not indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise fail("revised image soft mask is not a stream")
    width = resolved_get(mask, "/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise fail("revised image soft mask width is invalid")
    height = resolved_get(mask, "/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise fail("revised image soft mask height is invalid")
    bits = resolved_get(mask, "/BitsPerComponent")
    if (
        resolved_get(mask, "/Subtype") != "/Image"
        or stencil_mask(mask)
        or resolved_get(mask, "/ColorSpace") != "/DeviceGray"
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, _IMAGE_BITS, 16)
        or resolved_get(mask, "/Width") != resolved_get(source, "/Width")
        or height != resolved_get(source, "/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/SMaskInData"))
    ):
        raise fail("revised image soft mask format is unqualified")
    reversals = _image_decode(mask, indexed=False, channels=1)
    _check_matte_metadata(source, mask, reversals)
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
    marker = resolved_get(mask, "/ImageMask")
    width, height = resolved_get(mask, "/Width"), resolved_get(mask, "/Height")
    if (
        resolved_get(mask, "/Subtype") != "/Image"
        or not isinstance(marker, BooleanObject)
        or not marker.value
        or not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width != resolved_get(source, "/Width")
        or height != resolved_get(source, "/Height")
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
    width, height, bits = (
        resolved_get(mask, "/Width"),
        resolved_get(mask, "/Height"),
        resolved_get(mask, "/BitsPerComponent"),
    )
    if not isinstance(width, int) or not isinstance(height, int) or not isinstance(bits, int):
        raise fail("revised image soft mask dimensions are invalid")
    mask_before, mask_after = (decoder.decode_stream(mask_ref) for decoder in decoders)
    if width * height != pixels or len(mask_before) != ((width * bits + 7) // 8) * height:
        raise fail("revised image soft mask sample count differs")
    if mask_after != mask_before:
        raise fail("revised image soft mask pixels differ")
    if "/Matte" in mask:
        opaque = (
            all(value == _MAX_CODE for value in mask_before)
            if bits == _WIDE_MASK_BITS
            else all(value == (1 << bits) - 1 for value in unpack_codes(mask_before, bits, width))
        )
        if not opaque:
            raise fail("revised image soft mask Matte requires full opacity")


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
    width, height = resolved_get(mask, "/Width"), resolved_get(mask, "/Height")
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


@final
@dataclass(frozen=True, slots=True)
class _ImageExpectation:
    source: StreamObject
    before: bytes
    expected: bytes
    channels: int
    packed: tuple[int, int] | None


def _check_image_color_key(
    image: _ImageExpectation, candidate: StreamObject, after: bytes, operation: PaintOperation
) -> None:
    ranges = _image_color_key(image.source, image.channels)
    revised = _image_color_key(candidate, image.channels)
    if ranges is None:
        if revised is not None:
            raise fail("revised image color key differs")
        return
    if color_key_preserved(image.before, after, image.channels, ranges):
        if revised != ranges:
            raise fail("revised image color key differs")
        return
    expected = tuple((_MAX_CODE - high, _MAX_CODE - low) for low, high in ranges)
    if (
        not isinstance(operation, Invert)
        or resolved_get(image.source, "/ColorSpace") not in ("/DeviceGray", "/DeviceRGB")
        or revised != expected
    ):
        raise fail("revised image color key transparency differs")
    for offset in range(0, len(image.before), image.channels):
        was_masked = all(
            low <= image.before[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        is_masked = all(
            low <= after[offset + index] <= high for index, (low, high) in enumerate(expected)
        )
        if was_masked != is_masked:
            raise fail("revised image color key transparency differs")


def _check_packed_image_color_key(
    image: _ImageExpectation, candidate: StreamObject, after: bytes, operation: PaintOperation
) -> None:
    if image.packed is None:
        raise fail("revised image has no packed samples")
    bits, width = image.packed
    max_code = (1 << bits) - 1
    ranges = _image_color_key(image.source, 1, max_code)
    revised = _image_color_key(candidate, 1, max_code)
    if ranges is None:
        if revised is not None:
            raise fail("revised image color key differs")
        return
    before_codes = unpack_codes(image.before, bits, width)
    after_codes = unpack_codes(after, bits, width)
    if color_key_preserved(before_codes, after_codes, 1, ranges):
        if revised != ranges:
            raise fail("revised image color key differs")
        return
    expected = tuple((max_code - high, max_code - low) for low, high in ranges)
    if (
        not isinstance(operation, Invert)
        or resolved_get(image.source, "/ColorSpace") != "/DeviceGray"
        or revised != expected
    ):
        raise fail("revised image color key transparency differs")
    _check_packed_key_coverage(before_codes, after_codes, ranges[0], expected[0])


def _check_packed_key_coverage(
    before: list[int], after: list[int], source: tuple[int, int], revised: tuple[int, int]
) -> None:
    for original, updated in zip(before, after, strict=True):
        was_masked = source[0] <= original <= source[1]
        is_masked = revised[0] <= updated <= revised[1]
        if was_masked != is_masked:
            raise fail("revised image color key transparency differs")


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


def _profile_spec(
    source: StreamObject, decoder: IndependentContentDecoder, plan: TransformPlan | None = None
) -> CieSpec | None:
    space = resolved_get(source, "/ColorSpace")
    if space == "/DeviceCMYK" and plan is not None:
        return SpaceBuilder(decoder, plan.cmyk_profile, plan.cmyk_conversion).cmyk
    if not isinstance(space, ArrayObject):
        return None
    try:
        base = build_base_space(space, decoder.decode_stream)
    except SpaceError:
        return None
    if (
        not isinstance(base, CieSpace)
        or base.spec.kind not in ("icc", "calgray", "calrgb", "lab")
        or base.spec.channels not in (1, 3)
    ):
        return None
    return base.spec


def _profile_lab_decode(source: StreamObject, spec: CieSpec) -> tuple[tuple[Decimal, Decimal], ...]:
    raw = resolved_get(source, "/Decode")
    if raw is None:
        return spec.bounds()
    if (
        not isinstance(raw, ArrayObject)
        or len(raw) != spec.channels * 2
        or any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in raw)
    ):
        raise fail("Lab image Decode mapping is unqualified")
    return tuple(
        (Decimal(str(raw[index])), Decimal(str(raw[index + 1]))) for index in range(0, 6, 2)
    )


def _check_profile_format(
    source: StreamObject, candidate: StreamObject, channels: int, *, lab: bool = False
) -> int:
    """Check the 8-bit CIE source and its 16-bit device rewrite; return the pixel count."""
    family = "/DeviceGray" if channels == 1 else "/DeviceRGB"
    width, height = resolved_get(source, "/Width"), resolved_get(source, "/Height")
    candidate_decode = resolved_get(candidate, "/Decode")
    if (
        resolved_get(source, "/BitsPerComponent") != _IMAGE_BITS
        or any(key in source for key in ("/Matte", "/SMaskInData", "/Alternates", "/OPI"))
        or (not lab and "/Decode" in source)
        or isinstance(resolved_get(source, "/Mask"), ArrayObject)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
    ):
        raise fail("revised profile image has an unqualified source format")
    if (
        resolved_get(candidate, "/ColorSpace") != family
        or resolved_get(candidate, "/BitsPerComponent") != _WIDE_MASK_BITS
        or (candidate_decode is not None and not isinstance(candidate_decode, NullObject))
        or resolved_get(candidate, "/Width") != width
        or resolved_get(candidate, "/Height") != height
    ):
        raise fail("revised profile image is not a 16-bit device image")
    return width * height


def _check_wide_samples(
    before: bytes,
    after: bytes,
    channels: int,
    output_channels: int,
    expected: dict[bytes, tuple[Decimal, ...]],
) -> None:
    for index, offset in enumerate(range(0, len(before), channels)):
        output_offset = index * 2 * output_channels
        actual = after[output_offset : output_offset + 2 * output_channels]
        values = [
            Decimal(int.from_bytes(actual[item : item + 2], "big")) / _WIDE_MAX
            for item in range(0, len(actual), 2)
        ]
        wanted = expected[before[offset : offset + channels]]
        if any(abs(a - b) > SCREEN_TOLERANCE for a, b in zip(values, wanted, strict=True)):
            raise fail(f"revised profile image pixel {index} differs from the operation")


def _check_profile_image(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
    plan: TransformPlan | None = None,
) -> bool:
    """Check a CIE image rewritten as 16-bit screen color; False if it is not one."""
    source = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
    candidate = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(source, StreamObject) or not isinstance(candidate, StreamObject):
        return False
    spec = _profile_spec(source, decoders[0], plan)
    if spec is None:
        return False
    channels = spec.channels
    pixels = _check_profile_format(source, candidate, channels, lab=spec.kind == "lab")
    before = decoders[0].decode_stream(ref)
    after = decoders[1].decode_stream(ref)
    output_channels = 1 if channels == 1 else 3
    if len(before) != pixels * channels or len(after) != pixels * 2 * output_channels:
        raise fail("revised profile image sample count differs")
    samples = {before[offset : offset + channels] for offset in range(0, len(before), channels)}
    decode = _profile_lab_decode(source, spec) if spec.kind == "lab" else None
    sources = {
        sample: spec.clamp(
            tuple(
                low + (high - low) * Decimal(value) / _MAX_CODE
                for value, (low, high) in zip(sample, decode, strict=True)
            )
        )
        if decode is not None
        else tuple(Decimal(item) / _MAX_CODE for item in sample)
        for sample in samples
    }
    table = ScreenTable(decoders[0].policy)
    profile = decoders[0].decode_stream(spec.stream) if spec.stream is not None else b""
    if plan is not None and resolved_get(source, "/ColorSpace") == "/DeviceCMYK":
        profile = profile or plan.cmyk_profile or b""
    table.load({spec: list(sources.values())}, {spec: profile} if profile else {})
    family = "DeviceGray" if channels == 1 else "DeviceRGB"
    expected: dict[bytes, tuple[Decimal, ...]] = {}
    for sample, components in sources.items():
        screen = table.screen(spec, components)
        if screen is None:
            raise fail("revised profile image colors have no screen color")
        target = expected_color(PaintColor(family, screen.components), operation)
        if target.family != family:
            raise fail("revised profile image target leaves its family")
        expected[sample] = target.components
    _check_wide_samples(before, after, channels, output_channels, expected)
    _check_masks(decoders, ref, source, pixels)
    return True


def _check_masks(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    source: StreamObject,
    pixels: int,
) -> None:
    mask_ref = _image_soft_mask(source)
    explicit_ref = _image_explicit_mask(source)
    if mask_ref is not None:
        _check_image_mask_pixels(decoders, ref, mask_ref, pixels)
    if explicit_ref is not None:
        _check_explicit_mask_pixels(decoders, ref, explicit_ref, pixels)


def _check_bilevel_decode(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
) -> bool:
    """Check a 1-bit CCITT or JBIG2 image transformed through /Decode.

    The existing-object check already requires identical encoded data, filter, and parameters.
    """
    original = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
    if not isinstance(original, StreamObject):
        return False
    raw_filter = resolved_get(original, "/Filter")
    filters = raw_filter if isinstance(raw_filter, ArrayObject) else (raw_filter,)
    if not filters or str(filters[-1]) not in (
        "/CCITTFaxDecode",
        "/CCF",
        "/JBIG2Decode",
    ):
        return False
    updated = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(updated, StreamObject) or len(filters) != 1:
        raise fail("CCITT or JBIG2 image revision is unqualified")
    _check_bilevel_format(original)
    expected = _expected_bilevel_decode(original, operation)
    actual = _bilevel_decode(updated, source=False)
    if any(
        abs(left - right) > Decimal("0.000001")
        for left, right in zip(actual, expected, strict=True)
    ):
        raise fail("CCITT or JBIG2 Decode mapping differs from operation")
    return True


def _check_bilevel_format(source: StreamObject) -> None:
    if (
        resolved_get(source, "/ColorSpace") != "/DeviceGray"
        or resolved_get(source, "/BitsPerComponent") != 1
        or any(
            key in source
            for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData", "/Alternates", "/OPI")
        )
    ):
        raise fail("CCITT or JBIG2 image revision is unqualified")


def _expected_bilevel_decode(
    stream: StreamObject, operation: PaintOperation
) -> tuple[Decimal, Decimal]:
    before = _bilevel_decode(stream)
    targets = tuple(
        expected_color(PaintColor("DeviceGray", (value,)), operation) for value in before
    )
    if any(target.family != "DeviceGray" for target in targets):
        raise fail("CCITT or JBIG2 target cannot be represented as gray")
    return (targets[0].components[0], targets[1].components[0])


def _bilevel_decode(stream: StreamObject, *, source: bool = True) -> tuple[Decimal, Decimal]:
    decode = resolved_get(stream, "/Decode")
    if decode is None:
        return (Decimal(0), Decimal(1))
    if (
        not isinstance(decode, ArrayObject)
        or len(decode) != 2  # noqa: PLR2004 - one pair for one gray component
        or any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in decode)
    ):
        raise fail("CCITT or JBIG2 Decode mapping is invalid")
    pair = (Decimal(str(decode[0])), Decimal(str(decode[1])))
    if source and pair not in ((Decimal(0), Decimal(1)), (Decimal(1), Decimal(0))):
        raise fail("CCITT or JBIG2 Decode mapping is unqualified")
    if not source and any(not Decimal(0) <= value <= Decimal(1) for value in pair):
        raise fail("CCITT or JBIG2 Decode mapping is out of range")
    return pair


def _check_image_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
    plan: TransformPlan | None = None,
) -> None:
    """Check an image's decoded samples against the requested color operation."""
    if (
        _check_rgb_dct_decode(decoders, ref, operation)
        or _check_bilevel_decode(decoders, ref, operation)
        or _check_profile_image(decoders, ref, operation, plan)
        or _check_wide_device_image(decoders, ref, operation)
    ):
        return
    image = _image_expectation(decoders[0], ref, operation)
    mask_ref = _image_soft_mask(image.source)
    explicit_ref = _image_explicit_mask(image.source)
    after = decoders[1].decode_stream(ref)
    if after != image.expected:
        raise fail("revised image pixels differ from the requested operation")
    candidate = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(candidate, StreamObject):
        raise fail("revised image is not a stream")
    if image.packed is None:
        _check_image_color_key(image, candidate, after, operation)
        pixels = len(image.before) // image.channels
    else:
        _check_packed_image_color_key(image, candidate, after, operation)
        bits, width = image.packed
        pixels = width * (len(image.before) // ((width * bits + 7) // 8))
    if mask_ref is not None:
        _check_image_mask_pixels(decoders, ref, mask_ref, pixels)
    if explicit_ref is not None:
        _check_explicit_mask_pixels(decoders, ref, explicit_ref, pixels)


def _check_wide_device_image(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
) -> bool:
    source = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
    if (
        not isinstance(source, StreamObject)
        or resolved_get(source, "/BitsPerComponent") != _WIDE_MASK_BITS
    ):
        return False
    family = str(resolved_get(source, "/ColorSpace"))
    if family not in ("/DeviceGray", "/DeviceRGB") or any(
        key in source
        for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData", "/Alternates", "/OPI")
    ):
        raise fail("16-bit image format is unqualified")
    channels = 1 if family == "/DeviceGray" else 3
    width, height = resolved_get(source, "/Width"), resolved_get(source, "/Height")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise fail("16-bit image dimensions are invalid")
    _qualified_image_filter(source, width, channels, _WIDE_MASK_BITS)
    _check_wide_predictor(source)
    flags = _image_decode(source, indexed=False, channels=channels) or (False,) * channels
    before, after = (decoder.decode_stream(ref) for decoder in decoders)
    stride = channels * 2
    if len(before) != width * height * stride or len(after) != len(before):
        raise fail("16-bit image sample count differs")
    expected = bytearray()
    for offset in range(0, len(before), stride):
        expected.extend(
            _expected_wide_pixel(before[offset : offset + stride], channels, flags, operation)
        )
    if after != expected:
        raise fail("16-bit image samples differ from operation")
    return True


def _check_wide_predictor(source: StreamObject) -> None:
    parameters = resolved_get(source, "/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if any(
        isinstance(resolved, DictionaryObject) and resolved_get(resolved, "/Predictor", 1) != 1
        for item in values
        for resolved in (item.get_object() if isinstance(item, IndirectObject) else item,)
    ):
        raise fail("16-bit image predictor is unqualified")


def _expected_wide_pixel(
    pixel: bytes, channels: int, flags: tuple[bool, ...], operation: PaintOperation
) -> bytes:
    values = [int.from_bytes(pixel[index : index + 2], "big") for index in range(0, len(pixel), 2)]
    shown = tuple(
        Decimal(_WIDE_MAX - code if flags[index] else code) / _WIDE_MAX
        for index, code in enumerate(values)
    )
    color_family: ColorFamily = "DeviceGray" if channels == 1 else "DeviceRGB"
    target = expected_color(PaintColor(color_family, shown), operation)
    if target.family != color_family:
        raise fail("16-bit image target leaves its color family")
    result = bytearray()
    for index, component in enumerate(target.components):
        encoded = Decimal(1) - component if flags[index] else component
        code = int((encoded * _WIDE_MAX).to_integral_value(rounding=ROUND_HALF_EVEN))
        result.extend(code.to_bytes(2, "big"))
    return bytes(result)


def _rgb_dct(source: StreamObject) -> bool:
    raw = resolved_get(source, "/Filter")
    names = tuple(str(item) for item in raw) if isinstance(raw, ArrayObject) else (str(raw),)
    return (
        resolved_get(source, "/ColorSpace") == "/DeviceRGB"
        and bool(names)
        and names[-1] in _IMAGE_DCT_FILTERS
        and (
            len(names) == 1
            or (len(names) == _IMAGE_CHAIN_LENGTH and names[0] in _IMAGE_PLAIN_FILTERS)
        )
    )


def _rgb_dct_size(source: StreamObject) -> tuple[int, int]:
    width, height = resolved_get(source, "/Width"), resolved_get(source, "/Height")
    valid = all(
        (
            resolved_get(source, "/Subtype") == "/Image",
            resolved_get(source, "/BitsPerComponent") == _IMAGE_BITS,
            isinstance(width, int) and not isinstance(width, bool) and width > 0,
            isinstance(height, int) and not isinstance(height, bool) and height > 0,
            not any(key in source for key in ("/Matte", "/SMaskInData", "/Alternates", "/OPI")),
        )
    )
    if not valid:
        raise fail("RGB JPEG image format is unqualified")
    if not isinstance(width, int) or not isinstance(height, int):
        raise fail("RGB JPEG image dimensions are invalid")
    return width, height


def _check_rgb_dct_parameters(source: StreamObject) -> None:
    raw_filter = resolved_get(source, "/Filter")
    names = (
        tuple(str(item) for item in raw_filter)
        if isinstance(raw_filter, ArrayObject)
        else (str(raw_filter),)
    )
    parameters = resolved_get(source, "/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise fail("RGB JPEG parameters are unqualified")
    if len(names) == _IMAGE_CHAIN_LENGTH:
        outer = values[0].get_object() if isinstance(values[0], IndirectObject) else values[0]
        if not isinstance(outer, NullObject) and not (
            isinstance(outer, DictionaryObject) and not outer
        ):
            raise fail("RGB JPEG outer filter parameters are unqualified")
    item = values[-1].get_object() if isinstance(values[-1], IndirectObject) else values[-1]
    if not isinstance(item, NullObject) and (
        not isinstance(item, DictionaryObject)
        or (
            item
            and (
                set(item) != {"/ColorTransform"}
                or resolved_get(item, "/ColorTransform") not in (0, 1)
            )
        )
    ):
        raise fail("RGB JPEG parameters are unqualified")


def _check_rgb_dct_decode(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
) -> bool:
    original = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
    if not isinstance(original, StreamObject) or not _rgb_dct(original):
        return False
    updated = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(updated, StreamObject) or not isinstance(operation, (Invert, SetColor)):
        raise fail("RGB JPEG image revision is unqualified")
    width, height = _rgb_dct_size(original)
    _check_rgb_dct_parameters(original)
    before = _image_decode(original, indexed=False, channels=3) or (False,) * 3
    if isinstance(operation, SetColor):
        _check_rgb_dct_constant_decode(updated, operation)
    else:
        after = _image_decode(updated, indexed=False, channels=3)
        if after != tuple(not flag for flag in before):
            raise fail("RGB JPEG Decode mapping does not invert every component")
    source_samples, candidate_samples = (decoder.decode_stream(ref) for decoder in decoders)
    if len(source_samples) != width * height * 3 or candidate_samples != source_samples:
        raise fail("RGB JPEG encoded samples changed")
    _check_rgb_dct_color_key(original, updated)
    explicit_ref = _image_explicit_mask(original)
    if explicit_ref is not None:
        _check_explicit_mask_pixels(decoders, ref, explicit_ref, width * height)
    mask_ref = _image_soft_mask(original)
    if mask_ref is not None:
        _check_image_mask_pixels(decoders, ref, mask_ref, width * height)
        _check_rgb_dct_opaque_mask(decoders[0], mask_ref)
    return True


def _check_rgb_dct_opaque_mask(decoder: IndependentContentDecoder, ref: ObjectRef) -> None:
    mask = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    if not isinstance(mask, StreamObject) or any(_image_decode(mask, indexed=False, channels=1)):
        raise fail("RGB JPEG soft mask requires full opacity")
    bits, width = resolved_get(mask, "/BitsPerComponent"), resolved_get(mask, "/Width")
    if not isinstance(bits, int) or not isinstance(width, int):
        raise fail("RGB JPEG soft mask format is unqualified")
    decoded = decoder.decode_stream(ref)
    opaque = (
        all(value == _MAX_CODE for value in decoded)
        if bits == _WIDE_MASK_BITS
        else all(value == (1 << bits) - 1 for value in unpack_codes(decoded, bits, width))
    )
    if not opaque:
        raise fail("RGB JPEG soft mask requires full opacity")


def _check_rgb_dct_color_key(original: StreamObject, updated: StreamObject) -> None:
    if "/Mask" in original and not isinstance(
        original.raw_get("/Mask"), (ArrayObject, IndirectObject)
    ):
        raise fail("RGB JPEG mask is unqualified")
    if _image_color_key(updated, 3) != _image_color_key(original, 3):
        raise fail("RGB JPEG color key mask changed")


def _check_rgb_dct_constant_decode(source: StreamObject, operation: SetColor) -> None:
    raw = source.raw_get("/Decode") if "/Decode" in source else None
    if not isinstance(raw, ArrayObject) or len(raw) != 6:  # noqa: PLR2004 - three pairs
        raise fail("RGB JPEG constant Decode mapping is invalid")
    for index, component in enumerate(operation.target):
        pair = raw[index * 2 : index * 2 + 2]
        expected = component / _MAX_CODE
        if any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or abs(float(value) - expected) > _DECODE_PAIR_TOLERANCE
            for value in pair
        ):
            raise fail("RGB JPEG constant Decode mapping differs from the target")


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
    if (
        refs
        and inventory.catalog_features.output_intents
        and any(not _source_is_cmyk(decoders[0], ref) for ref in refs)
    ):
        raise fail("revised image may be remapped by an output intent")
    operation = _image_operation(plan, refs)
    if operation is None:
        return
    for ref in refs:
        _check_image_pixels(decoders, ref, operation, plan)
    for ref in image_uses - refs - protected_images:
        _check_unrevised_image(decoders[0], ref, operation)


def _source_is_cmyk(decoder: IndependentContentDecoder, ref: ObjectRef) -> bool:
    source = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    return isinstance(source, StreamObject) and resolved_get(source, "/ColorSpace") == "/DeviceCMYK"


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
    if isinstance(value, StreamObject):
        raw_filter = resolved_get(value, "/Filter")
        filters = raw_filter if isinstance(raw_filter, ArrayObject) else (raw_filter,)
        if len(filters) == 1 and str(filters[0]) in ("/CCITTFaxDecode", "/CCF", "/JBIG2Decode"):
            _check_bilevel_format(value)
            if _expected_bilevel_decode(value, operation) != _bilevel_decode(value):
                raise fail("page image was not recolored")
            return
    if isinstance(value, StreamObject) and _rgb_dct(value):
        raise fail("page image was not recolored")
    image = _image_expectation(decoder, ref, operation)
    if image.expected != image.before:
        raise fail("page image was not recolored")
