import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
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

from nvert.services.pdf.colors import (
    ColorFamily,
    ColorValue,
    channel,
    clamp,
    format_number,
    quantize,
)
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import InspectionError
from nvert.services.pdf.native import NativeImage, NativePage
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    Invert,
    PaintOperation,
    SetColor,
    TransformPolicy,
)
from nvert.services.pdf.pixels import color_key_preserved, map_packed, unpack_codes
from nvert.services.pdf.profiles import ScreenTable
from nvert.services.pdf.resolve import SpaceBuilder
from nvert.services.pdf.spaces import CieSpace, CieSpec, SpaceError, build_base_space
from nvert.services.pdf.types import (
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    ResourceBinding,
    ResourceStream,
)

_BASE_FILTERS: Final[frozenset[str]] = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_ASCII_FILTERS: Final[frozenset[str]] = frozenset(
    {"/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"}
)
_PLAIN_FILTERS: Final[frozenset[str]] = _ASCII_FILTERS | frozenset({"/RunLengthDecode", "/RL"})
_DCT_FILTERS: Final[frozenset[str]] = frozenset({"/DCTDecode", "/DCT"})
# Encoded bilevel data that only its /Decode mapping inverts; no decoder is needed.
_BILEVEL_FILTERS: Final[frozenset[str]] = frozenset({"/CCITTFaxDecode", "/CCF", "/JBIG2Decode"})
_BITS_PER_SAMPLE: Final[int] = 8
_WIDE_MASK_BITS: Final[int] = 16
_TIFF_PREDICTOR: Final[int] = 2
_PNG_PREDICTORS: Final[range] = range(10, 16)
_MAX_SAMPLE: Final[int] = 255
_WIDE_MAX: Final[int] = 65_535
_MAX_PROFILE_COLORS: Final[int] = 65_536
_PROFILE_KINDS: Final[frozenset[str]] = frozenset({"icc", "calgray", "calrgb", "lab"})
_CHAIN_LENGTH: Final[int] = 2
_INDEXED_SPACE_LENGTH: Final[int] = 4
_SIMPLE_SPACES: Final[Mapping[str, ColorFamily]] = {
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
    profile_specs: frozenset[CieSpec] = frozenset()


@final
@dataclass(frozen=True, slots=True)
class _Context:
    inventory: DocumentInventory
    decoder: IndependentContentDecoder
    protected: set[ObjectRef]
    resource_roles: dict[ObjectRef, tuple[ObjectRef, ...]]
    safe_form_owners: frozenset[ObjectRef]
    operation: ColorOperation
    policy: InspectionPolicy
    cmyk: _ProfileImage | None


@final
@dataclass(frozen=True, slots=True)
class _ProfileImage:
    """An 8-bit image in an ICCBased, CalGray, or CalRGB space, rewritten as 16-bit device color.

    Eight-bit samples cannot meet the screen tolerance once converted, so the recolored image
    stores its screen colors in DeviceGray or DeviceRGB at 16 bits per component.
    """

    spec: CieSpec
    profile: bytes


@final
@dataclass(frozen=True, slots=True)
class _IndexedPalette:
    family: ColorFamily
    hival: int
    lookup: bytes


@final
@dataclass(frozen=True, slots=True)
class _PackedImage:
    bits: int
    width: int
    height: int
    palette: _IndexedPalette | None = None


def _stencil(stream: StreamObject) -> bool:
    mask = resolved_get(stream, "/ImageMask")
    # pypdf's BooleanObject is truthy even when false; compare its value.
    return isinstance(mask, BooleanObject) and mask.value is True


def _sampled(stream: StreamObject) -> bool:
    """Report whether an image has no ImageMask entry or an explicit false one."""
    mask = resolved_get(stream, "/ImageMask")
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
    item = resolved_get(value, name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _flate_parameters(
    value: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = resolved_get(value, "/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise ValueError("image predictor is not qualified")
    if predictor == 1:
        if (
            any(str(key) not in allowed for key in value)
            or not _integer_parameter_is(value, "/Columns", width, width)
            or not _integer_parameter_is(value, "/Colors", channels, channels)
            or not _integer_parameter_is(value, "/BitsPerComponent", bits, bits)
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
    if name in _DCT_FILTERS:
        _dct_parameters(value)
        return
    if name in _PLAIN_FILTERS and value:
        raise ValueError("plain image filter has parameters")
    if name in ("/LZWDecode", "/LZW"):
        if not _integer_parameter_is(value, "/EarlyChange", 1, 1):
            raise ValueError("LZW filter parameters are not qualified")
        _flate_parameters(value, width, channels, bits, lzw=True)
        return
    if name in _BASE_FILTERS:
        _flate_parameters(value, width, channels, bits)


def _dct_parameters(value: DictionaryObject) -> None:
    if value and (set(value) != {"/ColorTransform"} or resolved_get(value, "/ColorTransform") != 0):
        raise ValueError("JPEG filter parameters are not qualified")


def _qualified_filters(
    stream: StreamObject,
    width: int,
    channels: int,
    bits: int = _BITS_PER_SAMPLE,
    *,
    jpeg_gray: bool = False,
) -> None:
    raw = resolved_get(stream, "/Filter")
    if raw is None:
        if "/DecodeParms" in stream:
            raise ValueError("unfiltered image has decoder parameters")
        return
    names = tuple(str(item) for item in raw) if isinstance(raw, ArrayObject) else (str(raw),)
    single = len(names) == 1 and (
        names[0] in _BASE_FILTERS | _PLAIN_FILTERS or (jpeg_gray and names[0] in _DCT_FILTERS)
    )
    chained = (
        len(names) == _CHAIN_LENGTH
        and names[0] in _PLAIN_FILTERS
        and (names[1] in _BASE_FILTERS or (jpeg_gray and names[1] in _DCT_FILTERS))
    )
    if not (single or chained):
        raise ValueError("image filter chain is not qualified")
    parameters = resolved_get(stream, "/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise ValueError("image filter parameters do not match the chain")
    for name, value in zip(names, values, strict=True):
        _filter_parameters(name, value, width, channels, bits)


def _shape(
    stream: StreamObject,
    decoder: IndependentContentDecoder,
    cmyk: _ProfileImage | None = None,
) -> tuple[ColorFamily | _IndexedPalette | _PackedImage | _ProfileImage, int]:
    if resolved_get(stream, "/Subtype") != "/Image" or not _sampled(stream):
        raise ValueError("object is not a color image")
    space = resolved_get(stream, "/ColorSpace")
    family: ColorFamily | _IndexedPalette | _ProfileImage | None = (
        _indexed_palette(space, decoder) or _profile_image(space, decoder)
        if isinstance(space, ArrayObject)
        else cmyk
        if space == "/DeviceCMYK"
        else _SIMPLE_SPACES.get(str(space))
    )
    bits = resolved_get(stream, "/BitsPerComponent")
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
    width, height = _dimensions(stream)
    if isinstance(family, _ProfileImage):
        return _profile_shape(stream, family, width, height, bits)
    channels = 1 if isinstance(family, _IndexedPalette) or family == "DeviceGray" else 3
    if bits != _BITS_PER_SAMPLE:
        if family != "DeviceGray" and not isinstance(family, _IndexedPalette):
            raise ValueError("packed image color space is not qualified")
        _qualified_filters(stream, width, 1, bits)
        palette = family if isinstance(family, _IndexedPalette) else None
        return _PackedImage(bits, width, height, palette), ((width * bits + 7) // 8) * height
    _qualified_filters(stream, width, channels, jpeg_gray=family == "DeviceGray")
    return family, width * height * channels


def _dimensions(stream: StreamObject) -> tuple[int, int]:
    width, height = resolved_get(stream, "/Width"), resolved_get(stream, "/Height")
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
    ):
        raise ValueError("image dimensions are invalid")
    return width, height


def _profile_image(space: ArrayObject, decoder: IndependentContentDecoder) -> _ProfileImage | None:
    try:
        base = build_base_space(space, decoder.decode_stream)
    except SpaceError:
        return None
    if (
        not isinstance(base, CieSpace)
        or base.spec.kind not in _PROFILE_KINDS
        or base.spec.channels not in (1, 3)
    ):
        return None
    profile = decoder.decode_stream(base.spec.stream) if base.spec.stream is not None else b""
    return _ProfileImage(base.spec, profile)


def _profile_shape(
    stream: StreamObject, image: _ProfileImage, width: int, height: int, bits: int
) -> tuple[_ProfileImage, int]:
    if bits != _BITS_PER_SAMPLE or ("/Decode" in stream and image.spec.kind != "lab"):
        raise ValueError("profile image depth or Decode mapping is not qualified")
    if image.spec.kind == "lab":
        _lab_decode(stream, image.spec)
    if isinstance(resolved_get(stream, "/Mask"), ArrayObject):
        raise ValueError("profile image color key mask is not qualified")
    channels = image.spec.channels
    _qualified_filters(stream, width, channels, jpeg_gray=channels == 1)
    return image, width * height * channels


def _wide_sample(value: Decimal) -> bytes:
    scaled = (clamp(value) * _WIDE_MAX).quantize(Decimal(1), ROUND_HALF_EVEN)
    return int(scaled).to_bytes(2, "big")


def _lab_decode(stream: StreamObject, spec: CieSpec) -> tuple[tuple[Decimal, Decimal], ...]:
    default = spec.bounds()
    raw = resolved_get(stream, "/Decode")
    if raw is None:
        return default
    if not isinstance(raw, ArrayObject) or len(raw) != spec.channels * 2:
        raise ValueError("Lab image Decode mapping is not qualified")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in raw):
        raise ValueError("Lab image Decode mapping is not qualified")
    return tuple(
        (Decimal(str(raw[index])), Decimal(str(raw[index + 1]))) for index in range(0, 6, 2)
    )


def _recolor_profile(
    data: bytes,
    image: _ProfileImage,
    operation: ColorOperation,
    policy: InspectionPolicy,
    stream: StreamObject,
) -> bytes:
    """Convert each distinct sample to screen color, apply the operation, and write 16 bits."""
    if isinstance(operation, Background):
        raise ValueError("background operation does not recolor images")
    channels = image.spec.channels
    samples = {data[offset : offset + channels] for offset in range(0, len(data), channels)}
    if len(samples) > _MAX_PROFILE_COLORS:
        raise ValueError("profile image has too many distinct colors to convert")
    decode = _lab_decode(stream, image.spec) if image.spec.kind == "lab" else None
    sources = {
        sample: image.spec.clamp(
            tuple(
                low + (high - low) * Decimal(value) / _MAX_SAMPLE
                for value, (low, high) in zip(sample, decode, strict=True)
            )
        )
        if decode is not None
        else tuple(Decimal(value) / _MAX_SAMPLE for value in sample)
        for sample in samples
    }
    table = ScreenTable(policy)
    table.load(
        {image.spec: list(sources.values())},
        {image.spec: image.profile} if image.profile else {},
    )
    targets: dict[bytes, bytes] = {}
    for sample, components in sources.items():
        screen = table.screen(image.spec, components)
        if screen is None:
            rejection = table.rejections[image.spec]
            raise ValueError(f"profile image colors cannot be converted: {rejection.message}")
        target = operation.apply(screen)
        if target.family != screen.family:
            raise ValueError("target color cannot be represented in the image color space")
        targets[sample] = b"".join(_wide_sample(value) for value in target.components)
    return b"".join(
        targets[data[offset : offset + channels]] for offset in range(0, len(data), channels)
    )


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


def _soft_mask_decode(mask: StreamObject) -> tuple[bool, ...]:
    try:
        return _decode_map(mask, indexed=False, channels=1)
    except ValueError as error:
        raise ValueError("image soft mask Decode mapping is not qualified") from error


def _matte_channels(stream: StreamObject, mask: StreamObject) -> bool:
    if "/Matte" not in mask:
        return False
    space = resolved_get(stream, "/ColorSpace")
    channels = 1 if space == "/DeviceGray" else 3 if space == "/DeviceRGB" else 0
    matte = mask.raw_get("/Matte")
    if (
        not isinstance(matte, ArrayObject)
        or len(matte) != channels
        or not channels
        or any(
            not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1
            for value in matte
        )
    ):
        raise ValueError("image soft mask Matte is not qualified")
    return True


def _opaque_matte_samples(
    matte: bool, reversals: tuple[bool, ...], decoded: bytes, bits: int, width: int
) -> None:
    if not matte:
        return
    opaque = (
        all(value == _MAX_SAMPLE for value in decoded)
        if bits == _WIDE_MASK_BITS
        else all(value == (1 << bits) - 1 for value in unpack_codes(decoded, bits, width))
    )
    if any(reversals) or not opaque:
        raise ValueError("image soft mask Matte requires full opacity")


def _soft_mask(stream: StreamObject, decoder: IndependentContentDecoder, pixels: int) -> None:
    if "/SMask" not in stream:
        return
    raw = stream.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise ValueError("image soft mask must be indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise ValueError("image soft mask is not a stream")
    width = resolved_get(mask, "/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise ValueError("image soft mask width is invalid")
    height = resolved_get(mask, "/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise ValueError("image soft mask height is invalid")
    bits = resolved_get(mask, "/BitsPerComponent")
    if (
        resolved_get(mask, "/Subtype") != "/Image"
        or not _sampled(mask)
        or resolved_get(mask, "/ColorSpace") != "/DeviceGray"
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, _BITS_PER_SAMPLE, 16)
        or resolved_get(mask, "/Width") != resolved_get(stream, "/Width")
        or height != resolved_get(stream, "/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/SMaskInData"))
    ):
        raise ValueError("image soft mask format is not qualified")
    reversals = _soft_mask_decode(mask)
    matte = _matte_channels(stream, mask)
    _qualified_filters(mask, width, 1, bits)
    decoded = decoder.decode_stream(ObjectRef(raw.idnum, raw.generation))
    if width * height != pixels or len(decoded) != ((width * bits + 7) // 8) * height:
        raise ValueError("image soft mask sample count differs from its dimensions")
    _opaque_matte_samples(matte, reversals, decoded, bits, width)


def _explicit_mask(stream: StreamObject, decoder: IndependentContentDecoder, pixels: int) -> None:
    if "/Mask" not in stream:
        return
    raw = stream.raw_get("/Mask")
    if isinstance(raw, ArrayObject):
        return
    if "/SMask" in stream or not isinstance(raw, IndirectObject):
        raise ValueError("image has conflicting or invalid mask definitions")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise ValueError("image explicit mask is not a stream")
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
        or width != resolved_get(stream, "/Width")
        or height != resolved_get(stream, "/Height")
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
        raise ValueError("image explicit mask format is not qualified")
    _decode_map(mask, indexed=False, channels=1)
    _qualified_filters(mask, width, 1, 1)
    decoded = decoder.decode_stream(ObjectRef(raw.idnum, raw.generation))
    if width * height != pixels or len(decoded) != ((width + 7) // 8) * height:
        raise ValueError("image explicit mask sample count differs")


def _samples(
    stream: StreamObject,
    decoder: IndependentContentDecoder,
    ref: ObjectRef,
    cmyk: _ProfileImage | None = None,
) -> tuple[bytes, ColorFamily | _IndexedPalette | _PackedImage | _ProfileImage, tuple[bool, ...]]:
    """Decode a qualified image with device or converted screen colors."""
    family, expected = _shape(stream, decoder, cmyk)
    channels = (
        family.spec.channels
        if isinstance(family, _ProfileImage)
        else 3
        if family == "DeviceRGB"
        else 1
    )
    indexed = (
        family.palette is not None
        if isinstance(family, _PackedImage)
        else isinstance(family, _IndexedPalette)
    )
    max_index = (1 << family.bits) - 1 if isinstance(family, _PackedImage) else _MAX_SAMPLE
    reversals = (
        ()
        if isinstance(family, _ProfileImage) and family.spec.kind == "lab"
        else _decode_map(stream, indexed=indexed, channels=channels, max_index=max_index)
    )
    pixels = (
        family.width * family.height if isinstance(family, _PackedImage) else expected // channels
    )
    _soft_mask(stream, decoder, pixels)
    _explicit_mask(stream, decoder, pixels)
    decoded = decoder.decode_stream(ref)
    if len(decoded) != expected:
        raise ValueError("image sample count differs from its dimensions")
    return decoded, family, reversals


def recolor_packed_gray(
    data: bytes,
    bits: int,
    width: int,
    operation: ColorOperation,
    reversals: tuple[bool, ...] = (),
) -> bytes:
    """Apply one color operation to packed DeviceGray samples at their bit depth."""
    step = _MAX_SAMPLE // ((1 << bits) - 1)

    def replace(code: int) -> int:
        target = recolor_samples(bytes((code * step,)), "DeviceGray", operation, reversals)[0]
        if target % step:
            raise ValueError("target color cannot be represented at image bit depth")
        return target // step

    return map_packed(data, bits, width, replace)


def _recolor_packed(
    data: bytes, shape: _PackedImage, operation: ColorOperation, reversals: tuple[bool, ...]
) -> bytes:
    palette = shape.palette
    if palette is None:
        return recolor_packed_gray(data, shape.bits, shape.width, operation, reversals)
    max_code = (1 << shape.bits) - 1

    def replace(code: int) -> int:
        target = _recolor_indices(bytes((code,)), palette, operation)[0]
        if target > max_code:
            raise ValueError("target palette index exceeds image bit depth")
        return target

    return map_packed(data, shape.bits, shape.width, replace)


def _recolor_sample(
    sample: bytes, family: ColorFamily, operation: PaintOperation, flags: tuple[bool, ...]
) -> bytes:
    source = ColorValue(
        family,
        tuple(
            channel(_MAX_SAMPLE - value if flags[index] else value)
            for index, value in enumerate(sample)
        ),
    )
    target = operation.apply(source)
    if target.family != family:
        raise ValueError("target color cannot be represented in the image color space")
    return bytes(
        _MAX_SAMPLE - quantize(value) if flags[index] else quantize(value)
        for index, value in enumerate(target.components)
    )


def recolor_samples(
    data: bytes, family: ColorFamily, operation: ColorOperation, reversals: tuple[bool, ...] = ()
) -> bytes:
    """Apply one color operation to byte-aligned device image samples."""
    if isinstance(operation, Background):
        return data
    channels = 1 if family == "DeviceGray" else 3
    flags = reversals or (False,) * channels
    if channels == 1:
        # Each distinct gray level maps once; translate applies the table to every sample.
        table = bytearray(range(256))
        for value in set(data):
            table[value] = _recolor_sample(bytes((value,)), family, operation, flags)[0]
        return data.translate(table)
    targets: dict[bytes, bytes] = {}
    updated = bytearray()
    for offset in range(0, len(data), channels):
        sample = data[offset : offset + channels]
        target = targets.get(sample)
        if target is None:
            target = targets[sample] = _recolor_sample(sample, family, operation, flags)
        updated += target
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
    if isinstance(raw, IndirectObject):
        return None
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


def _preserve_color_key(
    stream: StreamObject,
    before: bytes,
    after: bytes,
    channels: int,
    shape: _PackedImage | None = None,
) -> None:
    if shape is None:
        ranges = _color_key_ranges(stream, channels)
        samples: tuple[Sequence[int], Sequence[int]] = (before, after)
    else:
        ranges = _color_key_ranges(stream, 1, (1 << shape.bits) - 1)
        samples = (
            unpack_codes(before, shape.bits, shape.width),
            unpack_codes(after, shape.bits, shape.width),
        )
    if ranges is not None and not color_key_preserved(*samples, channels, ranges):
        raise ValueError("image color key transparency would change")


def _color_key_revision(
    stream: StreamObject,
    before: Sequence[int],
    after: Sequence[int],
    channels: int,
    operation: ColorOperation,
) -> bytes | None:
    bits = resolved_get(stream, "/BitsPerComponent")
    if not isinstance(bits, int) or isinstance(bits, bool):
        raise ValueError("image color key sample depth is invalid")
    max_code = (1 << bits) - 1
    ranges = _color_key_ranges(stream, channels, max_code)
    if ranges is None or color_key_preserved(before, after, channels, ranges):
        return None
    if not isinstance(operation, Invert):
        raise ValueError("image color key transparency would change")
    updated = tuple((max_code - high, max_code - low) for low, high in ranges)
    for offset in range(0, len(before), channels):
        was_masked = all(
            low <= before[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        is_masked = all(
            low <= after[offset + index] <= high for index, (low, high) in enumerate(updated)
        )
        if was_masked != is_masked:
            raise ValueError("image color key transparency would change")
    values = (str(item).encode("ascii") for pair in updated for item in pair)
    return b"[" + b" ".join(values) + b"]"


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
) -> tuple[bytes, bytes | None]:
    if isinstance(family, _PackedImage):
        updated = _recolor_packed(decoded, family, operation, reversals)
        if family.palette is not None:
            _preserve_color_key(stream, decoded, updated, 1, family)
            return updated, None
        mask = _color_key_revision(
            stream,
            unpack_codes(decoded, family.bits, family.width),
            unpack_codes(updated, family.bits, family.width),
            1,
            operation,
        )
        return updated, mask
    if isinstance(family, _IndexedPalette):
        updated = _recolor_indices(decoded, family, operation)
        _preserve_color_key(stream, decoded, updated, 1)
        return updated, None
    updated = recolor_samples(decoded, family, operation, reversals)
    channels = 1 if family == "DeviceGray" else 3
    mask = _color_key_revision(stream, decoded, updated, channels, operation)
    return updated, mask


def _scope_resources(
    image: NativeImage, page: NativePage, ref: ObjectRef, context: _Context
) -> tuple[ResourceBinding, ...]:
    if not image.invocation:
        if any(
            role not in context.safe_form_owners for role in context.resource_roles.get(ref, ())
        ):
            raise ValueError("image use is not an isolated resource")
        return context.inventory.page_resources[page.page_index].bindings
    return _form_resources(page, image.invocation, ref, context)


def _owned_bindings(
    scope: ResourceStream, owner_ref: ObjectRef, ref: ObjectRef, context: _Context
) -> tuple[ResourceBinding, ...]:
    roles = context.resource_roles.get(ref, ())
    if owner_ref not in roles or any(role not in context.safe_form_owners for role in roles):
        raise ValueError("image in a shared or protected Form is unsupported")
    return scope.bindings


def _form_resources(
    page: NativePage, invocation_index: int, ref: ObjectRef, context: _Context
) -> tuple[ResourceBinding, ...]:
    owner = page.invocations[invocation_index]
    if owner.kind not in ("form", "appearance") or owner.protected:
        raise ValueError("image in a shared or protected Form is unsupported")
    current = owner
    while True:
        owner_ref = ObjectRef(current.object_number, current.generation)
        scope = next(
            (item for item in context.inventory.resource_streams if item.stream == owner_ref),
            None,
        )
        if scope is None or scope.kind != "form":
            raise ValueError("image Form resources are not inventoried")
        if scope.resources_present:
            return _owned_bindings(scope, owner_ref, ref, context)
        if current.kind == "appearance":
            # An appearance starts from its own resources; it never inherits the page's.
            raise ValueError("image appearance has no resources")
        if current.parent == 0:
            if any(
                role not in context.safe_form_owners for role in context.resource_roles.get(ref, ())
            ):
                raise ValueError("image has a mixed resource role")
            return context.inventory.page_resources[page.page_index].bindings
        current = page.invocations[current.parent]


def _recolor_use(
    image: NativeImage,
    page: NativePage,
    context: _Context,
    cached: dict[ObjectRef, ObjectRevision | None],
) -> ObjectRevision | None:
    ref = ObjectRef(image.object_number, image.generation)
    page_resources = context.inventory.page_resources[page.page_index].bindings
    resources = _scope_resources(image, page, ref, context)
    binding = next(
        (
            item.target
            for item in resources
            if item.category == "/XObject" and item.name == image.resource.decode("latin-1")
        ),
        None,
    )
    if binding != ref:
        raise ValueError("image use is not an isolated resource")
    # A protected invocation, such as a soft-mask group, marks everything it invokes.
    if ref in context.protected or page.invocations[image.invocation].protected:
        raise ValueError("image has a protected or shared resource role")
    value = IndirectObject(ref.number, ref.generation, context.decoder.reader).get_object()
    if not isinstance(value, StreamObject):
        raise ValueError("image reference does not name a stream")
    if _device_image_remapped(value, page_resources, resources, context):
        raise ValueError("image device color may be remapped by a profile")
    if ref not in cached:
        cached[ref] = _recolor_image_stream(value, ref, context)
    return cached[ref]


def _recolor_image_stream(
    value: StreamObject, ref: ObjectRef, context: _Context
) -> ObjectRevision | None:
    if _stencil(value):
        # A stencil mask paints the current fill color, which content edits already handle.
        return None
    if _bilevel_filter(value):
        return _bilevel_revision(value, ref, context.operation)
    dct_revision = _rgb_dct_revision(value, context.decoder, ref, context.operation)
    if dct_revision is not None:
        return dct_revision
    if resolved_get(value, "/BitsPerComponent") == _WIDE_MASK_BITS:
        return _wide_device_revision(value, context.decoder, ref, context.operation)
    return _sample_revision(value, ref, context)


def _device_image_remapped(
    value: StreamObject,
    page_resources: tuple[ResourceBinding, ...],
    resources: tuple[ResourceBinding, ...],
    context: _Context,
) -> bool:
    cmyk = resolved_get(value, "/ColorSpace") == "/DeviceCMYK"
    return (context.inventory.catalog_features.output_intents and not cmyk) or any(
        item.category == "/ColorSpace"
        and item.name in (("/DefaultCMYK",) if cmyk else ("/DefaultGray", "/DefaultRGB"))
        for item in (*page_resources, *resources)
    )


def _wide_predictor_qualified(stream: StreamObject) -> bool:
    parameters = resolved_get(stream, "/DecodeParms")
    if parameters is None:
        return True
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    return all(
        not isinstance(resolved, DictionaryObject) or resolved_get(resolved, "/Predictor", 1) == 1
        for item in values
        for resolved in (item.get_object() if isinstance(item, IndirectObject) else item,)
    )


def _wide_pixel(
    sample: bytes, family: ColorFamily, flags: tuple[bool, ...], operation: ColorOperation
) -> bytes:
    if isinstance(operation, Background):
        raise ValueError("background operation does not recolor images")
    codes = [int.from_bytes(sample[index : index + 2], "big") for index in range(0, len(sample), 2)]
    shown = tuple(
        Decimal(_WIDE_MAX - code if flags[index] else code) / _WIDE_MAX
        for index, code in enumerate(codes)
    )
    color = operation.apply(ColorValue(family, shown))
    if color.family != family:
        raise ValueError("target color cannot be represented in the image color space")
    return b"".join(
        _wide_sample(Decimal(1) - value if flags[index] else value)
        for index, value in enumerate(color.components)
    )


def _wide_device_revision(
    stream: StreamObject,
    decoder: IndependentContentDecoder,
    ref: ObjectRef,
    operation: ColorOperation,
) -> ObjectRevision:
    """Recolor 16-bit device samples without reducing their precision."""
    if isinstance(operation, Background):
        raise ValueError("background operation does not recolor images")
    family = _SIMPLE_SPACES.get(str(resolved_get(stream, "/ColorSpace")))
    if (
        family is None
        or not _sampled(stream)
        or any(
            key in stream
            for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData", "/Alternates", "/OPI")
        )
    ):
        raise ValueError("16-bit image format is not qualified")
    width, height = _dimensions(stream)
    channels = 1 if family == "DeviceGray" else 3
    _qualified_filters(stream, width, channels, _WIDE_MASK_BITS)
    if not _wide_predictor_qualified(stream):
        raise ValueError("16-bit image predictor is not qualified")
    reversals = _decode_map(stream, indexed=False, channels=channels)
    decoded = decoder.decode_stream(ref)
    if len(decoded) != width * height * channels * 2:
        raise ValueError("16-bit image sample count differs from its dimensions")
    flags = reversals or (False,) * channels
    targets: dict[bytes, bytes] = {}
    result = bytearray()
    stride = channels * 2
    for offset in range(0, len(decoded), stride):
        sample = decoded[offset : offset + stride]
        target = targets.get(sample)
        if target is None:
            target = _wide_pixel(sample, family, flags, operation)
            targets[sample] = target
        result.extend(target)
    return ObjectRevision(ref, (), hashlib.sha256(decoded).hexdigest(), bytes(result))


def _sample_revision(
    value: StreamObject, ref: ObjectRef, context: _Context
) -> ObjectRevision | None:
    decoded, family, reversals = _samples(value, context.decoder, ref, context.cmyk)
    if isinstance(family, _ProfileImage):
        updated = _recolor_profile(decoded, family, context.operation, context.policy, value)
        space = b"/DeviceGray" if family.spec.channels == 1 else b"/DeviceRGB"
        rewritten = [("/ColorSpace", space), ("/BitsPerComponent", b"16")]
        if "/Decode" in value:
            rewritten.append(("/Decode", b"null"))
        return ObjectRevision(ref, tuple(rewritten), hashlib.sha256(decoded).hexdigest(), updated)
    updated, mask = _updated_image_samples(value, decoded, family, context.operation, reversals)
    if updated == decoded:
        return None
    entries = (("/Mask", mask),) if mask is not None else ()
    return ObjectRevision(ref, entries, hashlib.sha256(decoded).hexdigest(), updated)


def _opaque_rgb_jpeg_soft_mask(
    stream: StreamObject, decoder: IndependentContentDecoder, pixels: int
) -> None:
    if "/SMask" not in stream:
        return
    _soft_mask(stream, decoder, pixels)
    raw_mask = stream.raw_get("/SMask")
    if not isinstance(raw_mask, IndirectObject):
        raise ValueError("RGB JPEG soft mask is not qualified")
    mask = raw_mask.get_object()
    if not isinstance(mask, StreamObject) or any(_soft_mask_decode(mask)):
        raise ValueError("RGB JPEG soft mask requires full opacity")
    bits = resolved_get(mask, "/BitsPerComponent")
    width = resolved_get(mask, "/Width")
    if not isinstance(bits, int) or not isinstance(width, int):
        raise ValueError("RGB JPEG soft mask format is not qualified")
    decoded = decoder.decode_stream(ObjectRef(raw_mask.idnum, raw_mask.generation))
    opaque = (
        all(value == _MAX_SAMPLE for value in decoded)
        if bits == _WIDE_MASK_BITS
        else all(value == (1 << bits) - 1 for value in unpack_codes(decoded, bits, width))
    )
    if not opaque:
        raise ValueError("RGB JPEG soft mask requires full opacity")


def _bilevel_filter(stream: StreamObject) -> bool:
    """Report whether a stream's final filter produces bilevel image samples."""
    raw_filter = resolved_get(stream, "/Filter")
    names = (
        tuple(str(item) for item in raw_filter)
        if isinstance(raw_filter, ArrayObject)
        else (str(raw_filter),)
    )
    return bool(names) and names[-1] in _BILEVEL_FILTERS


def _bilevel_revision(
    stream: StreamObject, ref: ObjectRef, operation: ColorOperation
) -> ObjectRevision | None:
    """Transform a 1-bit CCITT or JBIG2 gray image through /Decode."""
    if isinstance(operation, Background):
        return None
    raw_filter = resolved_get(stream, "/Filter")
    names = (
        tuple(str(item) for item in raw_filter)
        if isinstance(raw_filter, ArrayObject)
        else (str(raw_filter),)
    )
    if len(names) != 1:
        raise ValueError("CCITT and JBIG2 images require a single filter")
    if (
        resolved_get(stream, "/ColorSpace") != "/DeviceGray"
        or resolved_get(stream, "/BitsPerComponent") != 1
        or any(
            key in stream
            for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData", "/Alternates", "/OPI")
        )
    ):
        raise ValueError("CCITT or JBIG2 image format is not qualified")
    decode = resolved_get(stream, "/Decode")
    current = (0, 1) if decode is None else tuple(decode) if isinstance(decode, ArrayObject) else ()
    if current not in ((0, 1), (1, 0)):
        raise ValueError("CCITT or JBIG2 Decode mapping is not qualified")
    target = tuple(
        operation.apply(ColorValue("DeviceGray", (Decimal(value),))) for value in current
    )
    if any(color.family != "DeviceGray" for color in target):
        raise ValueError("CCITT or JBIG2 target cannot be represented as gray")
    updated = tuple(color.components[0] for color in target)
    if updated == tuple(Decimal(value) for value in current):
        return None
    encoded = b"[" + b" ".join(format_number(value) for value in updated) + b"]"
    return ObjectRevision(ref, (("/Decode", encoded),))


def _rgb_dct_revision(
    stream: StreamObject,
    decoder: IndependentContentDecoder,
    ref: ObjectRef,
    operation: ColorOperation,
) -> ObjectRevision | None:
    raw_filter = resolved_get(stream, "/Filter")
    names = (
        tuple(str(item) for item in raw_filter)
        if isinstance(raw_filter, ArrayObject)
        else (str(raw_filter),)
    )
    if (
        not names
        or names[-1] not in _DCT_FILTERS
        or resolved_get(stream, "/ColorSpace") != "/DeviceRGB"
    ):
        return None
    if not (len(names) == 1 or (len(names) == _CHAIN_LENGTH and names[0] in _PLAIN_FILTERS)):
        raise ValueError("RGB JPEG filter chain is not qualified")
    if not isinstance(operation, (Invert, SetColor)):
        raise ValueError("RGB JPEG supports only inversion or a constant color")
    width, height = resolved_get(stream, "/Width"), resolved_get(stream, "/Height")
    if (
        resolved_get(stream, "/Subtype") != "/Image"
        or not _sampled(stream)
        or resolved_get(stream, "/BitsPerComponent") != _BITS_PER_SAMPLE
        or not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
        or any(key in stream for key in ("/Matte", "/SMaskInData", "/Alternates", "/OPI"))
    ):
        raise ValueError("RGB JPEG image format is not qualified")
    _rgb_dct_parameters(stream, names)
    reversals = _decode_map(stream, indexed=False, channels=3)
    samples = decoder.decode_stream(ref)
    if len(samples) != width * height * 3:
        raise ValueError("RGB JPEG sample count differs from its dimensions")
    _check_rgb_dct_mask(stream, decoder, width * height)
    _opaque_rgb_jpeg_soft_mask(stream, decoder, width * height)
    pairs = _rgb_dct_decode_pairs(operation, reversals)
    return ObjectRevision(ref, (("/Decode", b"[" + pairs + b"]"),))


def _rgb_dct_parameters(stream: StreamObject, names: tuple[str, ...]) -> None:
    parameters = resolved_get(stream, "/DecodeParms")
    if parameters is not None:
        values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
        if len(values) != len(names):
            raise ValueError("RGB JPEG parameters are not qualified")
        if len(names) == _CHAIN_LENGTH:
            outer = values[0].get_object() if isinstance(values[0], IndirectObject) else values[0]
            if not isinstance(outer, NullObject) and not (
                isinstance(outer, DictionaryObject) and not outer
            ):
                raise ValueError("RGB JPEG outer filter parameters are not qualified")
        value = values[-1].get_object() if isinstance(values[-1], IndirectObject) else values[-1]
        if not isinstance(value, NullObject) and (
            not isinstance(value, DictionaryObject)
            or (
                value
                and (
                    set(value) != {"/ColorTransform"}
                    or resolved_get(value, "/ColorTransform") not in (0, 1)
                )
            )
        ):
            raise ValueError("RGB JPEG parameters are not qualified")


def _check_rgb_dct_mask(
    stream: StreamObject, decoder: IndependentContentDecoder, pixels: int
) -> None:
    if "/Mask" not in stream:
        return
    raw = stream.raw_get("/Mask")
    if isinstance(raw, ArrayObject):
        _color_key_ranges(stream, 3)
    elif isinstance(raw, IndirectObject):
        _explicit_mask(stream, decoder, pixels)
    else:
        raise ValueError("RGB JPEG mask is not qualified")


def _rgb_dct_decode_pairs(operation: Invert | SetColor, reversals: tuple[bool, ...]) -> bytes:
    if isinstance(operation, SetColor):
        return b" ".join(
            f"{component / _MAX_SAMPLE:.8f} {component / _MAX_SAMPLE:.8f}".encode("ascii")
            for component in operation.target
        )
    return b" ".join(b"0 1" if flag else b"1 0" for flag in (reversals or (False,) * 3))


def _shared_appearances(
    inventory: DocumentInventory, pages: tuple[NativePage, ...]
) -> set[ObjectRef]:
    """Return appearances that an unselected page also shows; they do not own their images."""
    appearance_pages: dict[ObjectRef, set[int]] = defaultdict(set)
    for page_index, page_annotations in enumerate(inventory.page_annotations):
        for annotation in page_annotations.annotations:
            for use in annotation.appearances:
                appearance_pages[use.stream].add(page_index)
    selected = {page.page_index for page in pages}
    return {ref for ref, owners in appearance_pages.items() if owners - selected}


def _invoked_forms(pages: tuple[NativePage, ...]) -> tuple[set[ObjectRef], set[ObjectRef]]:
    invoked: set[ObjectRef] = set()
    protected: set[ObjectRef] = set()
    for page in pages:
        for invocation in page.invocations[1:]:
            if invocation.kind in ("form", "appearance"):
                ref = ObjectRef(invocation.object_number, invocation.generation)
                invoked.add(ref)
                if invocation.protected:
                    protected.add(ref)
    return invoked, protected


def _image_context(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> _Context:
    roles: dict[ObjectRef, list[ObjectRef]] = defaultdict(list)
    for resource in inventory.resource_streams:
        for binding in resource.bindings:
            if binding.category == "/XObject" and binding.target is not None:
                roles[binding.target].append(resource.stream)
    shared_appearances = _shared_appearances(inventory, pages)
    invoked_forms, protected_forms = _invoked_forms(pages)
    safe_form_owners = frozenset(
        scope.stream
        for scope in inventory.resource_streams
        if scope.kind == "form"
        and scope.resources_present
        and scope.stream in invoked_forms
        and scope.stream not in protected_forms
        and scope.stream not in shared_appearances
    )
    builder = SpaceBuilder(decoder, policy.cmyk_profile, policy.cmyk_conversion)
    spec = builder.cmyk
    cmyk = (
        _ProfileImage(
            spec,
            decoder.decode_stream(spec.stream)
            if spec.stream is not None
            else policy.cmyk_profile or b"",
        )
        if spec is not None
        else None
    )
    return _Context(
        inventory,
        decoder,
        _mask_roles(decoder, inventory),
        {ref: tuple(owners) for ref, owners in roles.items()},
        safe_form_owners,
        operation,
        policy.inspection,
        cmyk,
    )


def plan_images(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> ImageEdits:
    """Plan a conservative lossless subset of Image XObject color edits."""
    if (
        policy.images == "skip"
        or isinstance(operation, Background)
        or not any(image.object_number for page in pages for image in page.images)
    ):
        return ImageEdits((), (), 0, ())
    context = _image_context(decoder, inventory, pages, operation, policy)
    revised: dict[ObjectRef, ObjectRevision] = {}
    cached: dict[ObjectRef, ObjectRevision | None] = {}
    affected: set[int] = set()
    failures: list[ImageFailure] = []
    specs: set[CieSpec] = set()
    for page in pages:
        for image in page.images:
            span = page.spans[image.operator_span]
            if image.object_number == 0:
                continue
            ref = ObjectRef(image.object_number, image.generation)
            try:
                revision = _recolor_use(image, page, context, cached)
            except (InspectionError, ValueError) as error:
                failures.append(ImageFailure(page.page_index, ref, span.offset, str(error)))
                continue
            if revision is not None:
                revised[ref] = revision
                affected.add(page.page_index)
                value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
                if (
                    isinstance(value, StreamObject)
                    and resolved_get(value, "/ColorSpace") == "/DeviceCMYK"
                    and context.cmyk is not None
                ):
                    specs.add(context.cmyk.spec)
    return ImageEdits(
        tuple(
            revised[ref] for ref in sorted(revised, key=lambda item: (item.number, item.generation))
        ),
        tuple(sorted(affected)),
        len(revised),
        tuple(failures),
        frozenset(specs),
    )
