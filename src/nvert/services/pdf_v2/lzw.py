from nvert.services.pdf_v2.inspect import InspectionError

_CLEAR = 256
_END = 257
_FIRST_DYNAMIC = 258
_MAX_CODE = 4095
_MAX_WIDTH = 12
_BITS_PER_BYTE = 8


def _read_code(data: bytes, bit_offset: int, width: int) -> tuple[int, int]:
    if bit_offset + width > len(data) * _BITS_PER_BYTE:
        raise InspectionError("MALFORMED_INPUT", "incomplete LZW content stream")
    first = bit_offset // _BITS_PER_BYTE
    last = (bit_offset + width + _BITS_PER_BYTE - 1) // _BITS_PER_BYTE
    value = int.from_bytes(data[first:last], "big")
    shift = last * _BITS_PER_BYTE - bit_offset - width
    return (value >> shift) & ((1 << width) - 1), bit_offset + width


def _entry(code: int, table: dict[int, bytes], next_code: int, previous: bytes) -> bytes:
    if code in table:
        return table[code]
    if code == next_code and previous:
        return previous + previous[:1]
    raise InspectionError("MALFORMED_INPUT", "invalid LZW content code")


def _finish(data: bytes, bit_offset: int, output: bytearray) -> bytes:
    remaining = len(data) * _BITS_PER_BYTE - bit_offset
    if remaining >= _BITS_PER_BYTE or data[-1] & ((1 << remaining) - 1):
        raise InspectionError("MALFORMED_INPUT", "trailing LZW content data")
    return bytes(output)


def decode_lzw(data: bytes, limit: int) -> bytes:
    """Decode a default-early-change LZW stream within a byte limit."""
    table: dict[int, bytes] = {}
    next_code = _FIRST_DYNAMIC
    width = 9
    previous = b""
    saw_clear = False
    output = bytearray()
    bit_offset = 0
    while bit_offset < len(data) * _BITS_PER_BYTE:
        code, bit_offset = _read_code(data, bit_offset, width)
        if code == _CLEAR:
            table = {value: bytes((value,)) for value in range(_CLEAR)}
            next_code = _FIRST_DYNAMIC
            width = 9
            previous = b""
            saw_clear = True
            continue
        if not saw_clear:
            raise InspectionError("MALFORMED_INPUT", "LZW stream has no clear code")
        if code == _END:
            return _finish(data, bit_offset, output)
        phrase = _entry(code, table, next_code, previous)
        if len(output) + len(phrase) > limit:
            raise InspectionError("RESOURCE_LIMIT", "page exceeds decoder byte limit")
        output.extend(phrase)
        if previous and next_code <= _MAX_CODE:
            table[next_code] = previous + phrase[:1]
            next_code += 1
            if width < _MAX_WIDTH and next_code == (1 << width) - 1:
                width += 1
        previous = phrase
    raise InspectionError("MALFORMED_INPUT", "missing LZW end code")
