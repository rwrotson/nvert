import hashlib
import warnings
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import Final, final

from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject, StreamObject

from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import PARSER_ERRORS, InspectionError, RejectionCode
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.layout import PDF_WHITESPACE
from nvert.services.pdf.lzw import decode_lzw
from nvert.services.pdf.readers import strict_pypdf_reader
from nvert.services.pdf.types import DocumentInventory, InspectionPolicy, ObjectRef

_PREDICTOR_BITS: Final[int] = 8
_TIFF_PREDICTOR: Final[int] = 2
_MAX_PREDICTOR_COLORS: Final[int] = 16
_RUN_LENGTH_END: Final[int] = 128
_DOUBLE_FILTER_CHAIN: Final[int] = 2
_ASCII85_GROUP_LENGTH: Final[int] = 5
_ASCII85_MAX_VALUE: Final[int] = 0xFFFFFFFF


def strict_flate(data: bytes, remaining: int) -> bytes:
    """Decode complete Flate data within a byte limit."""
    if not data:
        return b""
    try:
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(data, remaining + 1)
    except zlib.error as error:
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, "invalid Flate content stream"
        ) from error
    if len(decoded) > remaining or decoder.unconsumed_tail:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    # Bytes after the end of the zlib stream, such as an end-of-line that Acrobat Distiller
    # counts in /Length, are ignored like every reader does; an edit re-encodes the stream.
    if not decoder.eof:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete Flate data")
    return decoded


def _hex_nibble(byte: int) -> int:
    if ord("0") <= byte <= ord("9"):
        return byte - ord("0")
    if ord("A") <= byte <= ord("F"):
        return byte - ord("A") + 10
    if ord("a") <= byte <= ord("f"):
        return byte - ord("a") + 10
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid ASCIIHex content stream")


def _append_hex_nibble(
    output: bytearray, high_nibble: int | None, nibble: int, limit: int
) -> int | None:
    if high_nibble is None:
        return nibble
    if len(output) >= limit:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
    output.append(high_nibble << 4 | nibble)
    return None


def _strict_ascii_hex(data: bytes, limit: int) -> bytes:
    output = bytearray()
    high_nibble: int | None = None
    for index, byte in enumerate(data):
        if byte in PDF_WHITESPACE:
            continue
        if byte == ord(">"):
            if any(tail not in PDF_WHITESPACE for tail in data[index + 1 :]):
                raise InspectionError(RejectionCode.MALFORMED_INPUT, "trailing ASCIIHex data")
            if high_nibble is not None:
                if len(output) >= limit:
                    raise InspectionError(
                        RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit"
                    )
                output.append(high_nibble << 4)
            return bytes(output)
        high_nibble = _append_hex_nibble(output, high_nibble, _hex_nibble(byte), limit)
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing ASCIIHex end marker")


def _strict_run_length(data: bytes, limit: int) -> bytes:
    output = bytearray()
    index = 0
    while index < len(data):
        control = data[index]
        index += 1
        if control == _RUN_LENGTH_END:
            if any(tail not in PDF_WHITESPACE for tail in data[index:]):
                raise InspectionError(RejectionCode.MALFORMED_INPUT, "trailing RunLength data")
            return bytes(output)
        length = control + 1 if control < _RUN_LENGTH_END else 257 - control
        payload_length = length if control < _RUN_LENGTH_END else 1
        if index + payload_length > len(data):
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete RunLength data")
        if len(output) + length > limit:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
        if control < _RUN_LENGTH_END:
            output.extend(data[index : index + length])
        else:
            output.extend(bytes((data[index],)) * length)
        index += payload_length
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing RunLength end marker")


def _append_ascii85_group(output: bytearray, digits: list[int], limit: int) -> None:
    count = len(digits) - 1 if len(digits) < _ASCII85_GROUP_LENGTH else 4
    if len(output) + count > limit:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
    value = 0
    padded = digits + [ord("u")] * (_ASCII85_GROUP_LENGTH - len(digits))
    for digit in padded:
        value = value * 85 + digit - ord("!")
    if value > _ASCII85_MAX_VALUE:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "ASCII85 tuple overflows")
    output.extend(value.to_bytes(4, "big")[:count])


def _consume_ascii85_byte(output: bytearray, digits: list[int], byte: int, limit: int) -> None:
    if byte in PDF_WHITESPACE:
        return
    if byte == ord("z"):
        if digits:
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "ASCII85 zero run splits a tuple")
        if len(output) + 4 > limit:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
        output.extend(b"\x00" * 4)
    elif ord("!") <= byte <= ord("u"):
        digits.append(byte)
        if len(digits) == _ASCII85_GROUP_LENGTH:
            _append_ascii85_group(output, digits, limit)
            digits.clear()
    else:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid ASCII85 content stream")


def _strict_ascii85(data: bytes, limit: int) -> bytes:
    framed = data.strip(PDF_WHITESPACE)
    if not framed.endswith(b"~>"):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing ASCII85 end marker")
    body = framed[2:-2] if framed.startswith(b"<~") else framed[:-2]
    output = bytearray()
    digits: list[int] = []
    for byte in body:
        _consume_ascii85_byte(output, digits, byte, limit)
    if len(digits) == 1:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete ASCII85 tuple")
    if digits:
        _append_ascii85_group(output, digits, limit)
    return bytes(output)


def _filter_parameters(stream: StreamObject, count: int) -> tuple[DictionaryObject, ...]:
    raw = resolved_get(stream, "/DecodeParms")
    if isinstance(raw, IndirectObject):
        raw = raw.get_object()
    if count > 1 and raw is not None and not isinstance(raw, ArrayObject):
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter parameters do not match"
        )
    values = raw if isinstance(raw, ArrayObject) else [raw] * count
    if len(values) != count:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter parameters do not match"
        )
    result = []
    for value in values:
        resolved = value.get_object() if isinstance(value, IndirectObject) else value
        if resolved is None or isinstance(resolved, NullObject):
            resolved = DictionaryObject()
        if not isinstance(resolved, DictionaryObject):
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content filter parameters are invalid"
            )
        result.append(resolved)
    return tuple(result)


def _parameter(parameters: DictionaryObject, name: str, default: int) -> int:
    value = parameters.get(name, default)
    if isinstance(value, IndirectObject):
        value = value.get_object()
    if not isinstance(value, int) or value < 1:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content predictor parameters are invalid"
        )
    return value


def _decode_tiff(data: bytes, row_width: int, colors: int) -> bytes:
    if len(data) % row_width:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete TIFF predictor row")
    output = bytearray(data)
    for row in range(0, len(output), row_width):
        for offset in range(colors, row_width):
            index = row + offset
            output[index] = (output[index] + output[index - colors]) & 255
    return bytes(output)


def _png_prediction(filter_byte: int, left: int, above: int, upper_left: int) -> int:
    match filter_byte:
        case 1:
            return left
        case 2:
            return above
        case 3:
            return (left + above) // 2
        case 4:
            estimate = left + above - upper_left
            distances = (
                abs(estimate - left),
                abs(estimate - above),
                abs(estimate - upper_left),
            )
            return (left, above, upper_left)[distances.index(min(distances))]
        case _:
            return 0


def _decode_png(data: bytes, row_width: int, colors: int, remaining: int) -> bytes:
    encoded_width = row_width + 1
    if len(data) % encoded_width:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete PNG predictor row")
    if len(data) // encoded_width * row_width > remaining:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    output = bytearray()
    previous = bytes(row_width)
    for row in range(0, len(data), encoded_width):
        filter_byte = data[row]
        if filter_byte not in (0, 1, 2, 3, 4):
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid PNG predictor filter")
        current = bytearray(data[row + 1 : row + encoded_width])
        for offset in range(row_width):
            left = current[offset - colors] if offset >= colors else 0
            above = previous[offset]
            upper_left = previous[offset - colors] if offset >= colors else 0
            prediction = _png_prediction(filter_byte, left, above, upper_left)
            current[offset] = (current[offset] + prediction) & 255
        output.extend(current)
        previous = bytes(current)
    return bytes(output)


def _apply_predictor(data: bytes, parameters: DictionaryObject, remaining: int) -> bytes:
    if any(
        str(key) not in {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
        for key in parameters
    ):
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content predictor parameters are not qualified"
        )
    predictor = _parameter(parameters, "/Predictor", 1)
    if predictor == 1:
        return data
    columns = _parameter(parameters, "/Columns", 1)
    colors = _parameter(parameters, "/Colors", 1)
    bits = _parameter(parameters, "/BitsPerComponent", _PREDICTOR_BITS)
    if bits not in (1, 2, 4, _PREDICTOR_BITS) or colors > _MAX_PREDICTOR_COLORS:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content predictor format is not qualified"
        )
    if predictor == _TIFF_PREDICTOR and bits != _PREDICTOR_BITS:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content TIFF predictor bit depth is not qualified"
        )
    row_width = (columns * colors * bits + 7) // 8
    bytes_per_pixel = max(1, (colors * bits + 7) // 8)
    if row_width > remaining:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    match predictor:
        case 2:
            return _decode_tiff(data, row_width, colors)
        case 10 | 11 | 12 | 13 | 14 | 15:
            return _decode_png(data, row_width, bytes_per_pixel, remaining)
        case _:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content predictor is not qualified"
            )


@final
@dataclass(frozen=True, slots=True)
class _Budget:
    output: int
    work: int
    clear_codes: int


def _decode_flate(data: bytes, parameters: DictionaryObject, budget: _Budget) -> bytes:
    predictor = _parameter(parameters, "/Predictor", 1)
    limit = budget.work if predictor != 1 else budget.output
    return _apply_predictor(strict_flate(data, limit), parameters, budget.output)


def _decode_lzw(data: bytes, parameters: DictionaryObject, budget: _Budget) -> bytes:
    if any(
        str(key) not in {"/EarlyChange", "/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
        for key in parameters
    ):
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "LZW parameters are not qualified")
    if _parameter(parameters, "/EarlyChange", 1) != 1:
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "LZW parameters are not qualified")
    predictor = _parameter(parameters, "/Predictor", 1)
    limit = budget.work if predictor != 1 else budget.output
    decoded = decode_lzw(data, limit, max_clear_codes=budget.clear_codes)
    return _apply_predictor(
        decoded,
        DictionaryObject(
            {key: value for key, value in parameters.items() if key != "/EarlyChange"}
        ),
        budget.output,
    )


def _decode_jpeg(data: bytes, parameters: DictionaryObject, budget: _Budget) -> bytes:
    if parameters and (
        set(parameters) != {"/ColorTransform"}
        or resolved_get(parameters, "/ColorTransform") not in (0, 1)
    ):
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "JPEG parameters are not qualified")
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "JPEG envelope is incomplete")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                if image.format != "JPEG" or image.mode not in ("L", "RGB"):
                    raise InspectionError(
                        RejectionCode.UNSUPPORTED_FILTER, "JPEG sample format is not qualified"
                    )
                transform = resolved_get(parameters, "/ColorTransform")
                if image.mode == "L" and transform == 1:
                    raise InspectionError(
                        RejectionCode.UNSUPPORTED_FILTER, "JPEG color transform is not qualified"
                    )
                width, height = image.size
                channels = 1 if image.mode == "L" else 3
                if width * height * channels > budget.output:
                    raise InspectionError(
                        RejectionCode.RESOURCE_LIMIT, "JPEG exceeds decoder byte limit"
                    )
                image.load()
                samples = image.tobytes()
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as error:
        raise InspectionError(
            RejectionCode.RESOURCE_LIMIT, "JPEG exceeds decoder byte limit"
        ) from error
    except (OSError, ValueError, UnidentifiedImageError) as error:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "JPEG data is invalid") from error
    return samples


def decode_plain_filter(name: str, data: bytes, limit: int) -> bytes:
    """Decode one ASCII or RunLength filter strictly within a byte limit."""
    match name:
        case "/ASCII85Decode" | "/A85":
            return _strict_ascii85(data, limit)
        case "/ASCIIHexDecode" | "/AHx":
            return _strict_ascii_hex(data, limit)
        case "/RunLengthDecode" | "/RL":
            return _strict_run_length(data, limit)
        case _:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content filter chain is not qualified"
            )


def _decode_filter_chain(
    names: tuple[str, ...],
    parameters: tuple[DictionaryObject, ...],
    raw: bytes,
    budget: _Budget,
) -> bytes:
    if len(names) == _DOUBLE_FILTER_CHAIN:
        if (
            names[1] not in ("/FlateDecode", "/Fl", "/LZWDecode", "/LZW", "/DCTDecode", "/DCT")
            or parameters[0]
        ):
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content filter chain is not qualified"
            )
        intermediate = decode_plain_filter(names[0], raw, budget.work)
        if names[1] in ("/LZWDecode", "/LZW"):
            return _decode_lzw(intermediate, parameters[1], budget)
        if names[1] in ("/DCTDecode", "/DCT"):
            return _decode_jpeg(intermediate, parameters[1], budget)
        return _decode_flate(intermediate, parameters[1], budget)
    if len(names) != 1:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter chain is not qualified"
        )
    return _decode_single_filter(names[0], parameters[0], raw, budget)


def _decode_single_filter(
    name: str, parameters: DictionaryObject, raw: bytes, budget: _Budget
) -> bytes:
    if name in ("/FlateDecode", "/Fl"):
        return _decode_flate(raw, parameters, budget)
    if name in ("/LZWDecode", "/LZW"):
        return _decode_lzw(raw, parameters, budget)
    if name in ("/DCTDecode", "/DCT"):
        return _decode_jpeg(raw, parameters, budget)
    if parameters:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter parameters are not qualified"
        )
    return decode_plain_filter(name, raw, budget.output)


def _validate_filter_data(stream: StreamObject, budget: _Budget) -> bytes | None:
    filters = resolved_get(stream, "/Filter")
    if filters is None:
        if resolved_get(stream, "/DecodeParms") is not None:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "parameters require a content filter"
            )
        return None
    if _is_jpeg_stream(stream) and resolved_get(stream, "/Subtype") != "/Image":
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "JPEG content is not qualified")
    names = (
        tuple(str(item) for item in filters)
        if isinstance(filters, ArrayObject)
        else (str(filters),)
    )
    # pypdf exposes no public accessor for the still-encoded stream bytes.
    raw = stream._data
    if len(raw) > budget.work:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
    parameters = _filter_parameters(stream, len(names))
    return _decode_filter_chain(names, parameters, raw, budget)


def _is_jpeg_stream(stream: StreamObject) -> bool:
    filters = resolved_get(stream, "/Filter")
    names = (
        tuple(str(item) for item in filters)
        if isinstance(filters, ArrayObject)
        else (str(filters),)
    )
    return (len(names) == 1 and names[0] in ("/DCTDecode", "/DCT")) or (
        len(names) == _DOUBLE_FILTER_CHAIN
        and names[0]
        in ("/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx", "/RunLengthDecode", "/RL")
        and names[1] in ("/DCTDecode", "/DCT")
    )


def _open_reader(source: bytes, password: str) -> PdfReader:
    try:
        return strict_pypdf_reader(source, password)
    except LimitReachedError as error:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "decoder input limit") from error
    except PARSER_ERRORS as error:
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, "cannot open PDF for decoding"
        ) from error


def _decode_ref(reader: PdfReader, ref: ObjectRef, budget: _Budget) -> bytes:
    try:
        stream = IndirectObject(ref.number, ref.generation, reader).get_object()
        if not isinstance(stream, StreamObject):
            raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "page content is not a stream")
        decoded, checked = _decode_checked_stream(stream, budget)
    except LimitReachedError as error:
        raise InspectionError(
            RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit"
        ) from error
    except InspectionError:
        raise
    except PARSER_ERRORS as error:
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, "cannot decode page content"
        ) from error
    if len(decoded) > budget.output:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    if checked is not None and decoded != checked:
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "content decoders disagree")
    return decoded


def _decode_checked_stream(stream: StreamObject, budget: _Budget) -> tuple[bytes, bytes | None]:
    checked = _validate_filter_data(stream, budget)
    if _is_jpeg_stream(stream):
        if checked is None:
            raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "JPEG has no decoded bytes")
        return checked, checked
    with apply_configuration(
        zlib_maximum_output_length=budget.work + 1,
        lzw_maximum_output_length=budget.output,
        stream_decoding_work_maximum_length=budget.work,
    ):
        return stream.get_data(), checked


def _page_budget(policy: InspectionPolicy, remaining: int) -> _Budget:
    return _Budget(remaining, policy.decode_work_bytes, policy.max_lzw_clear_codes)


def _check_source_size(source: bytes, policy: InspectionPolicy) -> None:
    if len(source) > policy.max_input_bytes:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds decoder byte limit")


def decode_with_reader(reader: PdfReader, ref: ObjectRef, policy: InspectionPolicy) -> bytes:
    """Decode one indirect stream through an already opened independent reader."""
    return _decode_ref(reader, ref, _page_budget(policy, policy.max_page_content_bytes))


def open_decoding_reader(source: bytes, policy: InspectionPolicy) -> PdfReader:
    """Open one independent reader for decoding several streams of a bounded snapshot."""
    _check_source_size(source, policy)
    return _open_reader(source, policy.password)


def decode_stream_bytes(
    source: bytes, ref: ObjectRef, *, policy: InspectionPolicy | None = None
) -> bytes:
    """Decode one indirect stream within the policy's input and page-content limits."""
    policy = policy or InspectionPolicy()
    return decode_with_reader(open_decoding_reader(source, policy), ref, policy)


class IndependentContentDecoder:
    """Decode inventoried page streams with independent byte limits."""

    def __init__(
        self,
        source: bytes,
        inventory: DocumentInventory,
        *,
        policy: InspectionPolicy | None = None,
    ) -> None:
        self._policy = policy or InspectionPolicy()
        _check_source_size(source, self._policy)
        if hashlib.sha256(source).hexdigest() != inventory.input_sha256:
            raise InspectionError(
                RejectionCode.SOURCE_CHANGED, "decoder input differs from inventory"
            )
        self._reader = _open_reader(source, self._policy.password)
        self._inventory = inventory

    @property
    def policy(self) -> InspectionPolicy:
        """Return the limits this decoder applies."""
        return self._policy

    @property
    def reader(self) -> PdfReader:
        """Return the independent reader opened on the decoder's snapshot."""
        return self._reader

    def decode_stream(self, ref: ObjectRef) -> bytes:
        """Decode one indirect stream within the policy's page-content limit."""
        return decode_with_reader(self._reader, ref, self._policy)

    def decode_page(self, page_index: int) -> tuple[bytes, ...]:
        """Return ordered decoded streams within the aggregate page limit."""
        if not 0 <= page_index < self._inventory.page_count:
            raise ValueError("page index is out of range")
        refs = self._inventory.page_contents[page_index].streams
        if len(refs) > self._policy.max_page_streams:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder stream limit")
        remaining = self._policy.max_page_content_bytes
        result = []
        for ref in refs:
            decoded = _decode_ref(self._reader, ref, _page_budget(self._policy, remaining))
            remaining -= len(decoded)
            result.append(decoded)
        return tuple(result)


def check_page_content_output(
    source: bytes,
    edited: set[ObjectRef],
    replacements: Mapping[ObjectRef, bytes] | None = None,
    *,
    policy: InspectionPolicy | None = None,
) -> None:
    """Reject edited pages whose aggregate decoded output exceeds the policy limit."""
    policy = policy or InspectionPolicy()
    inventory = inspect_bytes(source, policy)
    decoder = IndependentContentDecoder(source, inventory, policy=policy)
    check_decoded_page_output(inventory, decoder, edited, replacements or {}, policy)


def check_decoded_page_output(
    inventory: DocumentInventory,
    decoder: IndependentContentDecoder,
    edited: set[ObjectRef],
    updates: Mapping[ObjectRef, bytes],
    policy: InspectionPolicy,
) -> None:
    """Reject edited inventoried pages whose decoded output exceeds the policy limit."""
    # Patch application bounds each invoked stream; the native interpreter bounds whole pages.
    for page_index, contents in enumerate(inventory.page_contents):
        if not edited.intersection(contents.streams):
            continue
        total = 0
        for ref, decoded in zip(contents.streams, decoder.decode_page(page_index), strict=True):
            total += len(updates.get(ref, decoded))
            if total > policy.max_page_content_bytes:
                raise InspectionError(
                    RejectionCode.RESOURCE_LIMIT, "page content output exceeds byte limit"
                )
