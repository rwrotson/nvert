import re
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from io import BytesIO
from typing import Final, Literal, cast

from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    TextStringObject,
    read_object,
)

from nvert.services.pdf.colors import ColorFamily
from nvert.services.pdf.decode import _apply_predictor, decode_plain_filter, strict_flate
from nvert.services.pdf.errors import InspectionError
from nvert.services.pdf.lzw import INLINE_MAX_CLEAR_CODES, decode_lzw, inline_lzw_length
from nvert.services.pdf.native import InlineHeaderNames, inline_header_names

WHITESPACE: Final[bytes] = b"\x00\t\n\f\r "
DELIMITERS: Final[bytes] = WHITESPACE + b"()<>[]{}/%"
# "Named" is a color space resource; its images are located and preserved, never recolored.
type InlineFamily = ColorFamily | Literal["DeviceCMYK", "Indexed", "Named"]

# Both inline parsers read their key, color space, filter, and depth names from one native table.
_NAMES: Final[InlineHeaderNames] = inline_header_names()
_CHANNELS: Final[Mapping[str, tuple[InlineFamily, int]]] = {
    spelling: (cast(InlineFamily, full[1:]), channels)
    for spelling, (full, channels) in _NAMES.color_spaces.items()
    if channels
}
_INDEXED: Final[frozenset[str]] = frozenset(
    spelling for spelling, (full, _) in _NAMES.color_spaces.items() if full == "/Indexed"
)
_PARAMETERS: Final[frozenset[str]] = frozenset(_NAMES.keys)
_BIT_DEPTHS: Final[frozenset[int]] = _NAMES.bit_depths
_DECODE_PARAMETER_KEYS: Final[frozenset[str]] = frozenset(
    {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent", "/EarlyChange"}
)


def _filter_spellings(*names: str) -> frozenset[str]:
    return frozenset(spelling for spelling, full in _NAMES.filters.items() if full in names)


PLAIN_FILTERS: Final[frozenset[str]] = _filter_spellings(
    "/ASCIIHexDecode", "/ASCII85Decode", "/RunLengthDecode"
)
FLATE_FILTERS: Final[frozenset[str]] = _filter_spellings("/FlateDecode")
LZW_FILTERS: Final[frozenset[str]] = _filter_spellings("/LZWDecode")
DCT_FILTERS: Final[frozenset[str]] = _filter_spellings("/DCTDecode")
PRESERVED_FILTERS: Final[frozenset[str]] = _filter_spellings("/CCITTFaxDecode", "/JBIG2Decode")
_COMPRESSED_FILTERS: Final[frozenset[str]] = FLATE_FILTERS | LZW_FILTERS | DCT_FILTERS
_MIN_FILTER_CHAIN_LENGTH: Final[int] = 1
_MIN_ALIGNED_FILTERS: Final[int] = 2
_MAX_FILTER_CHAIN_LENGTH: Final[int] = 8
MAX_INLINE_SAMPLES: Final[int] = 4 * 1024 * 1024
MAX_INLINE_JPEG_BYTES: Final[int] = 8 * 1024 * 1024
_EIGHT_BITS: Final[int] = 8
_TIFF_PREDICTOR: Final[int] = 2
_PNG_PREDICTORS: Final[range] = range(10, 16)
_PNG_FIRST: Final[int] = 10
_INDEXED_ELEMENTS: Final[int] = 4
_MAX_INDEX: Final[int] = 255
_JPEG_PREFIX: Final[int] = 0xFF
_JPEG_RESTART_FIRST: Final[int] = 0xD0
_JPEG_RESTART_LAST: Final[int] = 0xD7
_JPEG_START: Final[int] = 0xD8
_JPEG_END: Final[int] = 0xD9
_JPEG_SCAN: Final[int] = 0xDA
_JPEG_TEM: Final[int] = 0x01
_JPEG_LENGTH_BYTES: Final[int] = 2
_RUN_LENGTH_END: Final[int] = 128
# Viewers that locate EI by searching the data stop at a delimited EI word.
_END_WORD: Final[re.Pattern[bytes]] = re.compile(
    rb"[\x00\t\n\f\r ]EI(?=[\x00\t\n\f\r ()<>\[\]{}/%]|\Z)"
)


@dataclass(frozen=True, slots=True)
class InlineImage:
    """Record one qualified inline image and its exact lexical envelope."""

    offset: int
    data: bytes
    header: bytes
    trailer: bytes
    family: InlineFamily
    channels: int
    bits: int
    width: int
    height: int
    filters: tuple[str, ...]
    samples: int
    stencil: bool = False
    decode_present: bool = False
    params_present: bool = False
    decode_reversals: tuple[bool, ...] | None = ()
    predictor: int | None = 1
    palette: tuple[ColorFamily, int, bytes] | None = None
    resource_name: str | None = None


def skip_comment(stream: BytesIO) -> None:
    """Advance past the rest of a content-stream comment."""
    while stream.read(1) not in (b"", b"\r", b"\n"):
        pass


def read_word(stream: BytesIO, first: bytes) -> bytes:
    """Read a regular-character token that starts with an already consumed byte."""
    word = bytearray(first)
    while character := stream.read(1):
        if character[0] in DELIMITERS:
            stream.seek(-1, 1)
            break
        word.extend(character)
    return bytes(word)


def read_operand(stream: BytesIO) -> PdfObject:
    """Read one content-stream operand without a document to resolve references."""
    try:
        return read_object(stream, None)
    except AssertionError as error:
        # pypdf asserts that a document exists when it meets an indirect reference (n g R).
        raise ValueError("content stream operand is an indirect reference") from error


def _next_character(stream: BytesIO) -> bytes:
    while character := stream.read(1):
        if character == b"%":
            skip_comment(stream)
        elif character[0] not in WHITESPACE:
            return character
    return b""


def _settings(stream: BytesIO) -> dict[str, PdfObject]:
    settings: dict[str, PdfObject] = {}
    while character := _next_character(stream):
        if character == b"I":
            if stream.read(1) != b"D" or stream.read(1) not in WHITESPACE:
                raise ValueError("inline image has no ID separator")
            return settings
        stream.seek(-1, 1)
        key = read_operand(stream)
        if not _next_character(stream):
            raise ValueError("inline image parameter has no value")
        stream.seek(-1, 1)
        value = read_operand(stream)
        if not isinstance(key, NameObject) or str(key) in settings:
            raise ValueError("inline image parameters are invalid")
        settings[str(key)] = value
    raise ValueError("inline image has no ID")


def _filters(raw_filter: PdfObject | None) -> tuple[str, ...]:
    if raw_filter is None:
        return ()
    if isinstance(raw_filter, NameObject):
        name = str(raw_filter)
        if name not in PLAIN_FILTERS | _COMPRESSED_FILTERS:
            raise ValueError("inline image filter is unsupported")
        return (name,)
    if isinstance(raw_filter, ArrayObject):
        if not _MIN_FILTER_CHAIN_LENGTH <= len(raw_filter) <= _MAX_FILTER_CHAIN_LENGTH or not all(
            isinstance(item, NameObject) for item in raw_filter
        ):
            raise ValueError("inline image filter chain is unsupported")
        names = tuple(str(item) for item in raw_filter)
        if (
            any(name not in PLAIN_FILTERS for name in names[:-1])
            or names[-1] not in (PLAIN_FILTERS | _COMPRESSED_FILTERS | PRESERVED_FILTERS)
            or (names[-1] in PRESERVED_FILTERS and len(names) < _MIN_ALIGNED_FILTERS)
        ):
            raise ValueError("inline image filter chain is unsupported")
        return names
    raise ValueError("inline image filter is unsupported")


def _single(settings: dict[str, PdfObject], short: str, long: str) -> PdfObject | None:
    # The native scanner rejects both spellings of one key; this parser must not pick one.
    if short in settings and long in settings:
        raise ValueError("inline image parameters are unsupported")
    return settings.get(short, settings.get(long))


def _decode_present(value: PdfObject | None, channels: int) -> bool:
    if value is None:
        return False
    if (
        not isinstance(value, ArrayObject)
        or len(value) != channels * 2
        or any(not isinstance(item, (NumberObject, FloatObject)) for item in value)
    ):
        raise ValueError("inline image Decode is unsupported")
    return True


def _decode_reversals(value: ArrayObject, channels: int) -> tuple[bool, ...] | None:
    pairs = tuple((value[index], value[index + 1]) for index in range(0, channels * 2, 2))
    if any(pair not in ((0, 1), (1, 0)) for pair in pairs):
        return None
    return tuple(pair == (1, 0) for pair in pairs)


def _parameters_present(value: PdfObject | None, filters: tuple[str, ...]) -> bool:
    if value is None:
        return False
    if not filters:
        raise ValueError("inline image DecodeParms is unsupported")
    if isinstance(value, NullObject):
        return _null_parameters_present(filters)
    if filters and filters[-1] in DCT_FILTERS:
        return _dct_parameters_present(value, filters)
    if isinstance(value, ArrayObject):
        value = _aligned_lossless_parameters(value, filters)
    if isinstance(value, NullObject):
        return False
    if (
        not filters
        or not isinstance(value, DictionaryObject)
        or len(value) > len(_DECODE_PARAMETER_KEYS)
        or any(
            str(key) not in _DECODE_PARAMETER_KEYS or not isinstance(item, NumberObject)
            for key, item in value.items()
        )
    ):
        raise ValueError("inline image DecodeParms is unsupported")
    return True


def _null_parameters_present(filters: tuple[str, ...]) -> bool:
    if len(filters) > 1 and filters[-1] in DCT_FILTERS:
        raise ValueError("inline JPEG DecodeParms is unsupported")
    return False


def _dct_parameters_present(value: PdfObject, filters: tuple[str, ...]) -> bool:
    if len(filters) > 1:
        if (
            not isinstance(value, ArrayObject)
            or len(value) != len(filters)
            or any(not isinstance(item, NullObject) for item in value[:-1])
        ):
            raise ValueError("inline JPEG DecodeParms is unsupported")
        value = cast(PdfObject, value[-1])
    if isinstance(value, NullObject):
        return False
    if isinstance(value, DictionaryObject) and not value:
        return False
    if (
        not isinstance(value, DictionaryObject)
        or set(value) != {NameObject("/ColorTransform")}
        or not isinstance(value["/ColorTransform"], NumberObject)
        or value["/ColorTransform"] not in (0, 1)
    ):
        raise ValueError("inline JPEG DecodeParms is unsupported")
    return True


def _aligned_lossless_parameters(value: ArrayObject, filters: tuple[str, ...]) -> PdfObject:
    if (
        len(filters) < _MIN_ALIGNED_FILTERS
        or filters[-1] not in FLATE_FILTERS | LZW_FILTERS
        or len(value) != len(filters)
        or any(not isinstance(item, NullObject) for item in value[:-1])
    ):
        raise ValueError("inline image DecodeParms is unsupported")
    return cast(PdfObject, value[-1])


def _recolor_predictor(
    value: PdfObject | None, filters: tuple[str, ...], width: int, channels: int, bits: int
) -> int | None:
    if value is None or isinstance(value, NullObject):
        return 1
    if isinstance(value, ArrayObject):
        value = value[-1]
    elif len(filters) != 1:
        return None
    if isinstance(value, NullObject):
        return 1
    if (
        not filters
        or filters[-1] not in FLATE_FILTERS | LZW_FILTERS
        or not isinstance(value, DictionaryObject)
    ):
        return None
    return _qualified_predictor(value, filters[-1] in LZW_FILTERS, width, channels, bits)


def _qualified_predictor(
    value: DictionaryObject, lzw: bool, width: int, channels: int, bits: int
) -> int | None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = value.get("/Predictor", 1)
    if (
        any(str(key) not in allowed for key in value)
        or not isinstance(predictor, NumberObject)
        or (lzw and value.get("/EarlyChange", 1) != 1)
    ):
        return None
    if predictor == 1:
        return (
            1
            if value.get("/Columns", width) == width
            and value.get("/Colors", channels) == channels
            and value.get("/BitsPerComponent", bits) == bits
            else None
        )
    if (
        (predictor != _TIFF_PREDICTOR and predictor not in _PNG_PREDICTORS)
        or (predictor == _TIFF_PREDICTOR and bits != _EIGHT_BITS)
        or value.get("/Columns", 1) != width
        or value.get("/Colors", 1) != channels
        or value.get("/BitsPerComponent", 8) != bits
    ):
        return None
    return int(predictor)


def _indexed_space(space: ArrayObject) -> tuple[InlineFamily, int]:
    if (
        len(space) != _INDEXED_ELEMENTS
        or not isinstance(space[0], NameObject)
        or str(space[0]) not in _INDEXED
        or not isinstance(space[1], NameObject)
        or not isinstance(space[2], NumberObject)
        or not 0 <= space[2] <= _MAX_INDEX
        or not isinstance(space[3], (ByteStringObject, TextStringObject))
    ):
        raise ValueError("inline Indexed color space is unsupported")
    base = _CHANNELS.get(str(space[1]))
    if base is None:
        raise ValueError("inline Indexed base is unsupported")
    lookup = space[3].original_bytes if isinstance(space[3], TextStringObject) else bytes(space[3])
    if len(lookup) != (space[2] + 1) * base[1]:
        raise ValueError("inline Indexed lookup length differs")
    return "Indexed", 1


def _validate_dct_format(filters: tuple[str, ...], bits: int, family: InlineFamily) -> None:
    if filters and filters[-1] in DCT_FILTERS and (bits != _EIGHT_BITS or family == "Indexed"):
        raise ValueError("inline JPEG color space or bit depth is unsupported")


def _check_interpolation(settings: dict[str, PdfObject]) -> None:
    # Interpolation is a rendering hint that leaves samples and colors unchanged.
    interpolate = _single(settings, "/I", "/Interpolate")
    if interpolate is not None and not isinstance(interpolate, BooleanObject):
        raise ValueError("inline image parameters are unsupported")


def _named_space(
    space: PdfObject, raw_filter: PdfObject | None, decode: PdfObject | None, parameters: object
) -> bool:
    # As in the native scanner: without a component count, only filtered data that delimits
    # itself, without channel-dependent /Decode or /DecodeParms, can be located.
    return (
        isinstance(space, NameObject)
        and str(space) not in _NAMES.color_spaces
        and raw_filter is not None
        and decode is None
        and parameters is None
    )


def _selected_space(
    space: PdfObject, raw_filter: PdfObject | None, decode: PdfObject | None, parameters: object
) -> tuple[InlineFamily, int]:
    selected = (
        _indexed_space(space) if isinstance(space, ArrayObject) else _CHANNELS.get(str(space))
    )
    if selected is not None:
        return selected
    if _named_space(space, raw_filter, decode, parameters):
        return ("Named", 0)
    raise ValueError("inline image color space is unsupported")


def _format(
    settings: dict[str, PdfObject],
) -> tuple[
    InlineFamily,
    int,
    int,
    int,
    int,
    int,
    tuple[str, ...],
    bool,
    bool,
    bool,
    tuple[bool, ...] | None,
    int | None,
]:
    width = _single(settings, "/W", "/Width")
    height = _single(settings, "/H", "/Height")
    bits = _single(settings, "/BPC", "/BitsPerComponent")
    space = _single(settings, "/CS", "/ColorSpace")
    raw_filter = _single(settings, "/F", "/Filter")
    decode = _single(settings, "/D", "/Decode")
    parameters = _single(settings, "/DP", "/DecodeParms")
    mask = _single(settings, "/IM", "/ImageMask")
    _check_interpolation(settings)
    stencil = isinstance(mask, BooleanObject) and mask.value
    if mask is not None and not isinstance(mask, BooleanObject):
        raise ValueError("inline image mask is unsupported")
    if stencil:
        # A stencil may state its only valid depth, /BPC 1, but never a color space.
        if (bits is not None and not (isinstance(bits, NumberObject) and bits == 1)) or (
            space is not None
        ):
            raise ValueError("inline stencil has color parameters")
        bits = NumberObject(1)
        space = NameObject("/DeviceGray")
    if (
        not isinstance(width, NumberObject)
        or not isinstance(height, NumberObject)
        or not isinstance(bits, NumberObject)
        or width <= 0
        or height <= 0
        or bits not in _BIT_DEPTHS
        or not isinstance(space, (NameObject, ArrayObject))
        or set(settings) - _PARAMETERS
    ):
        raise ValueError("inline image parameters are unsupported")
    family, channels = _selected_space(space, raw_filter, decode, parameters)
    if family == "Named":
        filters = _filters(raw_filter)
        return (
            "Named",
            0,
            int(bits),
            int(width),
            int(height),
            0,
            filters,
            False,
            False,
            False,
            (),
            None,
        )
    decoded_map = _decode_present(decode, channels)
    decode_reversals = (
        _decode_reversals(decode, channels) if isinstance(decode, ArrayObject) else ()
    )
    filters = _filters(raw_filter)
    params_present = _parameters_present(parameters, filters)
    predictor = _recolor_predictor(parameters, filters, width, channels, bits)
    if bits != _EIGHT_BITS and channels != 1:
        raise ValueError("inline image packed color space is unsupported")
    _validate_dct_format(filters, bits, family)
    samples = ((width * channels * bits + 7) // 8) * height
    if samples > MAX_INLINE_SAMPLES:
        raise ValueError("inline image sample count exceeds the qualified limit")
    return (
        family,
        channels,
        bits,
        width,
        height,
        samples,
        filters,
        stencil,
        decoded_map,
        params_present,
        decode_reversals,
        predictor,
    )


def _filtered_length(stream: BytesIO, filter_name: str, max_lzw_clear_codes: int) -> int:
    start = stream.tell()
    decoded = stream.getvalue()
    if filter_name in _COMPRESSED_FILTERS:
        return _compressed_length(decoded[start:], filter_name, max_lzw_clear_codes)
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


def _compressed_length(data: bytes, filter_name: str, max_lzw_clear_codes: int) -> int:
    if filter_name in FLATE_FILTERS:
        return _flate_length(data)
    if filter_name in LZW_FILTERS:
        try:
            return inline_lzw_length(data, max_clear_codes=max_lzw_clear_codes)
        except InspectionError as error:
            raise ValueError("inline image LZW data is invalid") from error
    return _jpeg_length(data)


def _run_length(stream: BytesIO) -> int:
    start = stream.tell()
    while control := stream.read(1):
        if control[0] == _RUN_LENGTH_END:
            return stream.tell() - start
        count = control[0] + 1 if control[0] < _RUN_LENGTH_END else 1
        if len(stream.read(count)) != count:
            break
    raise ValueError("inline image has no filter end marker")


def _jpeg_marker(data: bytes, position: int, limit: int, in_scan: bool) -> tuple[int, int]:
    while position < limit:
        byte = data[position]
        position += 1
        if byte != _JPEG_PREFIX:
            if in_scan:
                continue
            raise ValueError("inline JPEG marker is invalid")
        while position < limit and data[position] == _JPEG_PREFIX:
            position += 1
        if position >= limit:
            break
        marker = data[position]
        position += 1
        if in_scan and (marker == 0 or _JPEG_RESTART_FIRST <= marker <= _JPEG_RESTART_LAST):
            continue
        return marker, position
    return -1, position


def _jpeg_segment_end(data: bytes, position: int, limit: int) -> int:
    if limit - position < _JPEG_LENGTH_BYTES:
        raise ValueError("inline JPEG segment length is invalid")
    segment_length = int.from_bytes(data[position : position + _JPEG_LENGTH_BYTES], "big")
    if segment_length < _JPEG_LENGTH_BYTES or segment_length > limit - position:
        raise ValueError("inline JPEG segment length is invalid")
    return position + segment_length


def _jpeg_length(data: bytes) -> int:
    limit = min(len(data), MAX_INLINE_JPEG_BYTES)
    if data[:_JPEG_LENGTH_BYTES] != b"\xff\xd8":
        raise ValueError("inline JPEG start marker is invalid")
    position = _JPEG_LENGTH_BYTES
    in_scan = False
    saw_scan = False
    while position < limit:
        marker, position = _jpeg_marker(data, position, limit, in_scan)
        if marker < 0:
            break
        if marker == _JPEG_END and saw_scan:
            return position
        if marker in (0, _JPEG_TEM, _JPEG_START, _JPEG_END) or (
            _JPEG_RESTART_FIRST <= marker <= _JPEG_RESTART_LAST
        ):
            raise ValueError("inline JPEG marker is invalid")
        position = _jpeg_segment_end(data, position, limit)
        in_scan = marker == _JPEG_SCAN
        saw_scan |= in_scan
    raise ValueError("inline JPEG end marker is missing")


def _validate_chained_jpeg(filters: tuple[str, ...], encoded: bytes) -> None:
    if len(filters) <= _MIN_FILTER_CHAIN_LENGTH or filters[-1] not in DCT_FILTERS:
        return
    decoded = encoded
    try:
        for filter_name in filters[:-1]:
            decoded = decode_plain_filter(filter_name, decoded, MAX_INLINE_JPEG_BYTES)
    except InspectionError as error:
        raise ValueError("inline JPEG filter chain is invalid") from error
    if _jpeg_length(decoded) != len(decoded):
        raise ValueError("inline JPEG filter chain has trailing data")


def _flate_length(data: bytes) -> int:
    try:
        decoder = zlib.decompressobj()
        samples = decoder.decompress(data, MAX_INLINE_SAMPLES + 1)
    except zlib.error as error:
        raise ValueError("inline image Flate data is invalid") from error
    if len(samples) > MAX_INLINE_SAMPLES:
        raise ValueError("inline image Flate sample limit exceeded")
    if not decoder.eof:
        raise ValueError("inline image Flate stream is incomplete")
    return len(data) - len(decoder.unused_data)


def read_inline_image(stream: BytesIO, start: int, *, max_lzw_clear_codes: int) -> InlineImage:
    """Read one inline image after its BI operator, which begins at the start offset."""
    settings = _settings(stream)
    (
        family,
        channels,
        bits,
        width,
        height,
        samples,
        filters,
        stencil,
        decoded_map,
        params_present,
        decode_reversals,
        predictor,
    ) = _format(settings)
    palette = _inline_palette(settings) if family == "Indexed" else None
    resource_name = _inline_resource_name(settings) if family == "Named" else None
    offset = stream.tell()
    length = _filtered_length(stream, filters[0], max_lzw_clear_codes) if filters else samples
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length or stream.read(1) not in WHITESPACE:
        raise ValueError("inline image data length differs")
    _validate_chained_jpeg(filters, data)
    if _next_character(stream) != b"E" or stream.read(1) != b"I":
        raise ValueError("inline image has no EI")
    trailing = stream.read(1)
    if trailing and trailing[0] not in DELIMITERS:
        raise ValueError("inline image EI is not delimited")
    if trailing:
        stream.seek(-1, 1)
    decoded = stream.getvalue()
    return InlineImage(
        offset,
        data,
        decoded[start:offset],
        decoded[offset + length : stream.tell()],
        family,
        channels,
        bits,
        width,
        height,
        filters,
        samples,
        stencil,
        decoded_map,
        params_present,
        decode_reversals,
        predictor,
        palette,
        resource_name,
    )


def _inline_resource_name(settings: dict[str, PdfObject]) -> str:
    space = _single(settings, "/CS", "/ColorSpace")
    if not isinstance(space, NameObject):
        raise ValueError("inline named color space is invalid")
    return str(space)


def _inline_palette(settings: dict[str, PdfObject]) -> tuple[ColorFamily, int, bytes] | None:
    space = _single(settings, "/CS", "/ColorSpace")
    if not isinstance(space, ArrayObject):
        raise ValueError("inline Indexed color space is unsupported")
    base = _CHANNELS[str(space[1])][0]
    if base not in ("DeviceGray", "DeviceRGB"):
        return None
    lookup = space[3].original_bytes if isinstance(space[3], TextStringObject) else bytes(space[3])
    return base, int(space[2]), lookup


def resolve_named_inline(image: InlineImage, resource: PdfObject) -> InlineImage:
    """Qualify a named inline image against one direct device or Indexed resource."""
    if image.family != "Named" or image.resource_name is None:
        raise ValueError("inline image has no named color space")
    if isinstance(resource, NameObject):
        selected = _CHANNELS.get(str(resource))
        if selected is None or selected[0] not in ("DeviceGray", "DeviceRGB"):
            raise ValueError("inline named color space is unsupported")
        family, channels = selected
        palette = None
    elif isinstance(resource, ArrayObject):
        family, channels = _indexed_space(resource)
        base = _CHANNELS[str(resource[1])][0]
        if base not in ("DeviceGray", "DeviceRGB"):
            raise ValueError("inline named Indexed base is unsupported")
        lookup = (
            resource[3].original_bytes
            if isinstance(resource[3], TextStringObject)
            else bytes(resource[3])
        )
        palette = (base, int(resource[2]), lookup)
    else:
        raise ValueError("inline named color space is unsupported")
    if image.bits != _EIGHT_BITS and channels != 1:
        raise ValueError("inline named packed color space is unsupported")
    _validate_dct_format(image.filters, image.bits, family)
    samples = ((image.width * channels * image.bits + 7) // 8) * image.height
    if samples > MAX_INLINE_SAMPLES:
        raise ValueError("inline named image sample count exceeds the qualified limit")
    return replace(
        image,
        family=family,
        channels=channels,
        samples=samples,
        decode_reversals=(),
        predictor=1,
        palette=palette,
    )


def scan_inline_images(
    decoded: bytes, *, max_lzw_clear_codes: int = INLINE_MAX_CLEAR_CODES
) -> tuple[InlineImage, ...]:
    """Find qualified inline images without native lexical records."""
    stream = BytesIO(decoded)
    images = []
    while token := stream.read(1):
        if token[0] in WHITESPACE:
            continue
        if token == b"%":
            skip_comment(stream)
            continue
        if token.isalpha() or token in (b"'", b'"'):
            start = stream.tell() - 1
            if read_word(stream, token) == b"BI":
                images.append(
                    read_inline_image(stream, start, max_lzw_clear_codes=max_lzw_clear_codes)
                )
            continue
        stream.seek(-1, 1)
        read_operand(stream)
    return tuple(images)


def decode_inline_samples(image: InlineImage, *, max_lzw_clear_codes: int) -> bytes:
    """Decode an inline image's filter chain to exactly its declared sample bytes."""
    if image.predictor is None:
        raise ValueError("inline image DecodeParms recoloring is unsupported")
    predicted_size = image.samples + (image.height if image.predictor >= _PNG_FIRST else 0)
    decoded = image.data
    try:
        for index, filter_name in enumerate(image.filters):
            if filter_name in LZW_FILTERS:
                decoded = decode_lzw(decoded, predicted_size, max_clear_codes=max_lzw_clear_codes)
            elif filter_name in FLATE_FILTERS:
                decoded = strict_flate(decoded, predicted_size)
            else:
                last = index == len(image.filters) - 1
                limit = image.samples if last else 2 * MAX_INLINE_SAMPLES
                decoded = decode_plain_filter(filter_name, decoded, limit)
        if image.predictor != 1:
            parameters = DictionaryObject(
                {
                    NameObject("/Predictor"): NumberObject(image.predictor),
                    NameObject("/Columns"): NumberObject(image.width),
                    NameObject("/Colors"): NumberObject(image.channels),
                    NameObject("/BitsPerComponent"): NumberObject(image.bits),
                }
            )
            decoded = _apply_predictor(decoded, parameters, image.samples)
    except InspectionError as error:
        raise ValueError("inline image filter data is invalid") from error
    if len(decoded) != image.samples:
        raise ValueError("inline image decoded sample count differs")
    return decoded


def inline_clear_codes(policy_limit: int) -> int:
    """Return the LZW clear-code limit that both inline scanners accept."""
    return min(policy_limit, INLINE_MAX_CLEAR_CODES)


def has_end_word(data: bytes) -> bool:
    """Report whether inline data contains an EI word that a searching viewer would end at."""
    # The ID separator precedes the data, so a leading EI is also delimited.
    return _END_WORD.search(b" " + data) is not None
