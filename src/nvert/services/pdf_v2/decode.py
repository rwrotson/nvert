import hashlib
import zlib
from collections.abc import Mapping

from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject, StreamObject

from nvert.services.pdf_v2.errors import PARSER_ERRORS, InspectionError, RejectionCode
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.lzw import decode_lzw
from nvert.services.pdf_v2.readers import strict_pypdf_reader
from nvert.services.pdf_v2.types import MAX_QUALIFIED_CONTENT_BYTES, DocumentInventory, ObjectRef

_PREDICTOR_BITS = 8
_MAX_PREDICTOR_COLORS = 16
_PDF_WHITESPACE = b"\x00\t\n\x0c\r "
_RUN_LENGTH_END = 128
_DOUBLE_FILTER_CHAIN = 2
_ASCII85_GROUP_LENGTH = 5
_ASCII85_MAX_VALUE = 0xFFFFFFFF


def _strict_flate(data: bytes, remaining: int) -> bytes:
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
    if not decoder.eof or decoder.unused_data:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete or trailing Flate data")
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
        if byte in _PDF_WHITESPACE:
            continue
        if byte == ord(">"):
            if any(tail not in _PDF_WHITESPACE for tail in data[index + 1 :]):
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
            if any(tail not in _PDF_WHITESPACE for tail in data[index:]):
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
    if byte in _PDF_WHITESPACE:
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
    framed = data.strip(_PDF_WHITESPACE)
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
    raw = stream.get("/DecodeParms")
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
    if bits != _PREDICTOR_BITS or colors > _MAX_PREDICTOR_COLORS:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content predictor format is not qualified"
        )
    row_width = columns * colors
    if row_width > remaining:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    match predictor:
        case 2:
            return _decode_tiff(data, row_width, colors)
        case 10 | 11 | 12 | 13 | 14 | 15:
            return _decode_png(data, row_width, colors, remaining)
        case _:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content predictor is not qualified"
            )


def _decode_flate(
    data: bytes, parameters: DictionaryObject, remaining: int, work_limit: int
) -> bytes:
    predictor = _parameter(parameters, "/Predictor", 1)
    limit = work_limit if predictor != 1 else remaining
    return _apply_predictor(_strict_flate(data, limit), parameters, remaining)


def _decode_lzw(data: bytes, parameters: DictionaryObject, remaining: int) -> bytes:
    if any(str(key) not in {"/EarlyChange", "/Predictor"} for key in parameters):
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "LZW parameters are not qualified")
    if (
        _parameter(parameters, "/EarlyChange", 1) != 1
        or _parameter(parameters, "/Predictor", 1) != 1
    ):
        raise InspectionError(RejectionCode.UNSUPPORTED_FILTER, "LZW parameters are not qualified")
    return decode_lzw(data, remaining)


def _decode_plain_filter(name: str, data: bytes, limit: int) -> bytes:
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
    remaining: int,
    work_limit: int,
) -> bytes:
    if len(names) == _DOUBLE_FILTER_CHAIN:
        if names[1] not in ("/FlateDecode", "/Fl", "/LZWDecode", "/LZW") or parameters[0]:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "content filter chain is not qualified"
            )
        intermediate = _decode_plain_filter(names[0], raw, work_limit)
        if names[1] in ("/LZWDecode", "/LZW"):
            return _decode_lzw(intermediate, parameters[1], remaining)
        return _decode_flate(intermediate, parameters[1], remaining, work_limit)
    if len(names) != 1:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter chain is not qualified"
        )
    if names[0] in ("/FlateDecode", "/Fl"):
        return _decode_flate(raw, parameters[0], remaining, work_limit)
    if names[0] in ("/LZWDecode", "/LZW"):
        return _decode_lzw(raw, parameters[0], remaining)
    if parameters[0]:
        raise InspectionError(
            RejectionCode.UNSUPPORTED_FILTER, "content filter parameters are not qualified"
        )
    return _decode_plain_filter(names[0], raw, remaining)


def _validate_filter_data(stream: StreamObject, remaining: int, work_limit: int) -> bytes | None:
    filters = stream.get("/Filter")
    if filters is None:
        if stream.get("/DecodeParms") is not None:
            raise InspectionError(
                RejectionCode.UNSUPPORTED_FILTER, "parameters require a content filter"
            )
        return None
    names = (
        tuple(str(item) for item in filters)
        if isinstance(filters, ArrayObject)
        else (str(filters),)
    )
    raw = stream._data
    if len(raw) > work_limit:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder work limit")
    parameters = _filter_parameters(stream, len(names))
    return _decode_filter_chain(names, parameters, raw, remaining, work_limit)


def _open_reader(source: bytes) -> PdfReader:
    try:
        return strict_pypdf_reader(source)
    except LimitReachedError as error:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "decoder input limit") from error
    except PARSER_ERRORS as error:
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, "cannot open PDF for decoding"
        ) from error


def _decode_ref(reader: PdfReader, ref: ObjectRef, remaining: int, work_limit: int) -> bytes:
    try:
        stream = IndirectObject(ref.number, ref.generation, reader).get_object()
        if not isinstance(stream, StreamObject):
            raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "page content is not a stream")
        checked = _validate_filter_data(stream, remaining, work_limit)
        with apply_configuration(
            zlib_maximum_output_length=work_limit + 1,
            lzw_maximum_output_length=remaining,
            stream_decoding_work_maximum_length=work_limit,
        ):
            decoded = stream.get_data()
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
    if len(decoded) > remaining:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
    if checked is not None and decoded != checked:
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "content decoders disagree")
    return decoded


def decode_stream_bytes(
    source: bytes,
    ref: ObjectRef,
    *,
    max_input_bytes: int = 128 * 1024 * 1024,
    max_decoded_bytes: int = MAX_QUALIFIED_CONTENT_BYTES,
    _reader: PdfReader | None = None,
) -> bytes:
    """Decode one indirect stream within input and decoded-byte limits."""
    if min(max_input_bytes, max_decoded_bytes) <= 0:
        raise ValueError("decoder limits must be positive")
    if len(source) > max_input_bytes:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds decoder byte limit")
    reader = _reader if _reader is not None else _open_reader(source)
    return _decode_ref(reader, ref, max_decoded_bytes, max_decoded_bytes * 4)


class IndependentContentDecoder:
    """Decode inventoried page streams with independent byte limits."""

    def __init__(
        self,
        source: bytes,
        inventory: DocumentInventory,
        *,
        max_input_bytes: int = 128 * 1024 * 1024,
        max_decoded_bytes: int = MAX_QUALIFIED_CONTENT_BYTES,
        max_streams: int = 64,
    ) -> None:
        if min(max_input_bytes, max_decoded_bytes, max_streams) <= 0:
            raise ValueError("decoder limits must be positive")
        if len(source) > max_input_bytes:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds decoder byte limit")
        if hashlib.sha256(source).hexdigest() != inventory.input_sha256:
            raise InspectionError(
                RejectionCode.SOURCE_CHANGED, "decoder input differs from inventory"
            )
        self._reader = _open_reader(source)
        self._inventory = inventory
        self._max_decoded_bytes = max_decoded_bytes
        self._max_streams = max_streams

    def decode_page(self, page_index: int) -> tuple[bytes, ...]:
        """Return ordered decoded streams within the aggregate page limit."""
        if not 0 <= page_index < self._inventory.page_count:
            raise ValueError("page index is out of range")
        refs = self._inventory.page_contents[page_index].streams
        if len(refs) > self._max_streams:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder stream limit")
        remaining = self._max_decoded_bytes
        result = []
        for ref in refs:
            decoded = _decode_ref(self._reader, ref, remaining, self._max_decoded_bytes * 4)
            remaining -= len(decoded)
            result.append(decoded)
        return tuple(result)


def check_page_content_output(
    source: bytes, edited: set[ObjectRef], replacements: Mapping[ObjectRef, bytes] | None = None
) -> None:
    """Reject edited pages whose aggregate decoded output exceeds the qualified limit."""
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    updates = replacements or {}
    for page_index, contents in enumerate(inventory.page_contents):
        if not edited.intersection(contents.streams):
            continue
        total = 0
        for ref, decoded in zip(contents.streams, decoder.decode_page(page_index), strict=True):
            total += len(updates.get(ref, decoded))
            if total > MAX_QUALIFIED_CONTENT_BYTES:
                raise InspectionError(
                    RejectionCode.RESOURCE_LIMIT, "page content output exceeds byte limit"
                )
