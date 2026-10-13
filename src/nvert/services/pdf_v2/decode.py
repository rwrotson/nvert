import hashlib
import zlib
from base64 import a85decode
from io import BytesIO

from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError, PdfReadError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject, StreamObject

from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef

_PREDICTOR_BITS = 8
_MAX_PREDICTOR_COLORS = 16


def _strict_flate(data: bytes, remaining: int) -> bytes:
    if not data:
        return b""
    try:
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(data, remaining + 1)
    except zlib.error as error:
        raise InspectionError("MALFORMED_INPUT", "invalid Flate content stream") from error
    if len(decoded) > remaining or decoder.unconsumed_tail:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
    if not decoder.eof or decoder.unused_data:
        raise InspectionError("MALFORMED_INPUT", "incomplete or trailing Flate data")
    return decoded


def _filter_parameters(stream: StreamObject, count: int) -> tuple[DictionaryObject, ...]:
    raw = stream.get("/DecodeParms")
    if isinstance(raw, IndirectObject):
        raw = raw.get_object()
    if count > 1 and raw is not None and not isinstance(raw, ArrayObject):
        raise InspectionError("UNSUPPORTED_FILTER", "content filter parameters do not match")
    values = raw if isinstance(raw, ArrayObject) else [raw] * count
    if len(values) != count:
        raise InspectionError("UNSUPPORTED_FILTER", "content filter parameters do not match")
    result = []
    for value in values:
        resolved = value.get_object() if isinstance(value, IndirectObject) else value
        if resolved is None or isinstance(resolved, NullObject):
            resolved = DictionaryObject()
        if not isinstance(resolved, DictionaryObject):
            raise InspectionError("UNSUPPORTED_FILTER", "content filter parameters are invalid")
        result.append(resolved)
    return tuple(result)


def _parameter(parameters: DictionaryObject, name: str, default: int) -> int:
    value = parameters.get(name, default)
    if isinstance(value, IndirectObject):
        value = value.get_object()
    if not isinstance(value, int) or value < 1:
        raise InspectionError("UNSUPPORTED_FILTER", "content predictor parameters are invalid")
    return value


def _decode_tiff(data: bytes, row_width: int, colors: int) -> bytes:
    if len(data) % row_width:
        raise InspectionError("MALFORMED_INPUT", "incomplete TIFF predictor row")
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
        raise InspectionError("MALFORMED_INPUT", "incomplete PNG predictor row")
    if len(data) // encoded_width * row_width > remaining:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
    output = bytearray()
    previous = bytes(row_width)
    for row in range(0, len(data), encoded_width):
        filter_byte = data[row]
        if filter_byte not in (0, 1, 2, 3, 4):
            raise InspectionError("MALFORMED_INPUT", "invalid PNG predictor filter")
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
            "UNSUPPORTED_FILTER", "content predictor parameters are not qualified"
        )
    predictor = _parameter(parameters, "/Predictor", 1)
    if predictor == 1:
        return data
    columns = _parameter(parameters, "/Columns", 1)
    colors = _parameter(parameters, "/Colors", 1)
    bits = _parameter(parameters, "/BitsPerComponent", _PREDICTOR_BITS)
    if bits != _PREDICTOR_BITS or colors > _MAX_PREDICTOR_COLORS:
        raise InspectionError("UNSUPPORTED_FILTER", "content predictor format is not qualified")
    row_width = columns * colors
    if row_width > remaining:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
    match predictor:
        case 2:
            return _decode_tiff(data, row_width, colors)
        case 10 | 11 | 12 | 13 | 14 | 15:
            return _decode_png(data, row_width, colors, remaining)
        case _:
            raise InspectionError("UNSUPPORTED_FILTER", "content predictor is not qualified")


def _validate_filter_data(stream: StreamObject, remaining: int, work_limit: int) -> bytes | None:
    filters = stream.get("/Filter")
    if filters is None:
        if stream.get("/DecodeParms") is not None:
            raise InspectionError("UNSUPPORTED_FILTER", "parameters require a content filter")
        return None
    names = (
        tuple(str(item) for item in filters)
        if isinstance(filters, ArrayObject)
        else (str(filters),)
    )
    raw = stream._data
    if len(raw) > work_limit:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder work limit")
    parameters = _filter_parameters(stream, len(names))
    match names:
        case ("/ASCII85Decode" | "/A85", "/FlateDecode" | "/Fl"):
            if parameters[0]:
                raise InspectionError("UNSUPPORTED_FILTER", "ASCII85 parameters are not qualified")
            try:
                raw = a85decode(raw, adobe=True, ignorechars=b"\x00\t\n\x0c\r ")
            except ValueError as error:
                raise InspectionError(
                    "MALFORMED_INPUT", "invalid ASCII85 content stream"
                ) from error
        case ("/FlateDecode" | "/Fl",):
            pass
        case _:
            raise InspectionError("UNSUPPORTED_FILTER", "content filter chain is not qualified")
    predictor = _parameter(parameters[-1], "/Predictor", 1)
    limit = work_limit if predictor != 1 else remaining
    return _apply_predictor(_strict_flate(raw, limit), parameters[-1], remaining)


def _decode_ref(reader: PdfReader, ref: ObjectRef, remaining: int, work_limit: int) -> bytes:
    try:
        stream = IndirectObject(ref.number, ref.generation, reader).get_object()
        if not isinstance(stream, StreamObject):
            raise InspectionError("PARSER_DISAGREEMENT", "page content is not a stream")
        checked = _validate_filter_data(stream, remaining, work_limit)
        with apply_configuration(
            zlib_maximum_output_length=work_limit + 1,
            stream_decoding_work_maximum_length=work_limit,
        ):
            decoded = stream.get_data()
    except LimitReachedError as error:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder work limit") from error
    except PdfReadError as error:
        raise InspectionError("MALFORMED_INPUT", "cannot decode page content") from error
    if len(decoded) > remaining:
        raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
    if checked is not None and decoded != checked:
        raise InspectionError("PARSER_DISAGREEMENT", "content decoders disagree")
    return decoded


def decode_stream_bytes(
    source: bytes,
    ref: ObjectRef,
    *,
    max_input_bytes: int = 128 * 1024 * 1024,
    max_decoded_bytes: int = 4 * 1024 * 1024,
) -> bytes:
    """Decode one indirect stream within input and decoded-byte limits."""
    if min(max_input_bytes, max_decoded_bytes) <= 0:
        raise ValueError("decoder limits must be positive")
    if len(source) > max_input_bytes:
        raise InspectionError("RESOURCE_LIMIT", "input exceeds decoder byte limit")
    reader = PdfReader(BytesIO(source), strict=True)
    return _decode_ref(reader, ref, max_decoded_bytes, max_decoded_bytes * 4)


class IndependentContentDecoder:
    """Decode inventoried page streams with independent byte limits."""

    def __init__(
        self,
        source: bytes,
        inventory: DocumentInventory,
        *,
        max_input_bytes: int = 128 * 1024 * 1024,
        max_decoded_bytes: int = 4 * 1024 * 1024,
        max_streams: int = 64,
    ) -> None:
        if min(max_input_bytes, max_decoded_bytes, max_streams) <= 0:
            raise ValueError("decoder limits must be positive")
        if len(source) > max_input_bytes:
            raise InspectionError("RESOURCE_LIMIT", "input exceeds decoder byte limit")
        if hashlib.sha256(source).hexdigest() != inventory.input_sha256:
            raise InspectionError("SOURCE_CHANGED", "decoder input differs from inventory")
        self._reader = PdfReader(BytesIO(source), strict=True)
        self._inventory = inventory
        self._max_decoded_bytes = max_decoded_bytes
        self._max_streams = max_streams

    def decode_page(self, page_index: int) -> tuple[bytes, ...]:
        """Return ordered decoded streams within the aggregate page limit."""
        if not 0 <= page_index < self._inventory.page_count:
            raise ValueError("page index is out of range")
        refs = self._inventory.page_contents[page_index].streams
        if len(refs) > self._max_streams:
            raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder stream limit")
        remaining = self._max_decoded_bytes
        result = []
        for ref in refs:
            decoded = _decode_ref(self._reader, ref, remaining, self._max_decoded_bytes * 4)
            remaining -= len(decoded)
            result.append(decoded)
        return tuple(result)
