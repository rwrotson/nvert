from collections.abc import Iterable, Iterator
from typing import Final

from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.layout import PDF_WHITESPACE

_CLEAR: Final[int] = 256
_END: Final[int] = 257
_FIRST_DYNAMIC: Final[int] = 258
_MAX_CODE: Final[int] = 4095
_MAX_WIDTH: Final[int] = 12
_BITS_PER_BYTE: Final[int] = 8
_MAX_INLINE_ENCODED_BYTES: Final[int] = 8 * 1024 * 1024
# Matches kMaxClearCodes in the native inline image scanner (scan.cc).
INLINE_MAX_CLEAR_CODES: Final[int] = 1_024
_LITERALS: Final[tuple[bytes, ...]] = tuple(bytes((value,)) for value in range(_CLEAR))


def _read_code(data: bytes, bit_offset: int, width: int) -> tuple[int, int]:
    if bit_offset + width > len(data) * _BITS_PER_BYTE:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "incomplete LZW content stream")
    first = bit_offset // _BITS_PER_BYTE
    last = (bit_offset + width + _BITS_PER_BYTE - 1) // _BITS_PER_BYTE
    value = int.from_bytes(data[first:last], "big")
    shift = last * _BITS_PER_BYTE - bit_offset - width
    return (value >> shift) & ((1 << width) - 1), bit_offset + width


def _entry(code: int, table: dict[int, bytes], next_code: int, previous: bytes) -> bytes:
    if code < _CLEAR:
        return _LITERALS[code]
    if code in table:
        return table[code]
    if code == next_code and previous:
        return previous + previous[:1]
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid LZW content code")


def _finish(data: bytes, bit_offset: int, output: bytearray) -> bytes:
    # Readers ignore the padding bits after the end code and an end-of-line, such as one that
    # Acrobat Distiller counts in /Length; any other byte after the code is rejected.
    tail = data[(bit_offset + _BITS_PER_BYTE - 1) // _BITS_PER_BYTE :]
    if any(byte not in PDF_WHITESPACE for byte in tail):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "trailing LZW content data")
    return bytes(output)


def _clear(table: dict[int, bytes], clear_count: int, max_clear_codes: int) -> int:
    clear_count += 1
    if clear_count > max_clear_codes:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "LZW clear-code limit exceeded")
    table.clear()
    return clear_count


def decode_lzw(data: bytes, limit: int, *, max_clear_codes: int) -> bytes:
    """Decode a default-early-change LZW stream within a byte limit."""
    table: dict[int, bytes] = {}
    next_code = _FIRST_DYNAMIC
    width = 9
    previous = b""
    saw_clear = False
    clear_count = 0
    output = bytearray()
    bit_offset = 0
    while bit_offset < len(data) * _BITS_PER_BYTE:
        code, bit_offset = _read_code(data, bit_offset, width)
        if code == _CLEAR:
            clear_count = _clear(table, clear_count, max_clear_codes)
            next_code = _FIRST_DYNAMIC
            width = 9
            previous = b""
            saw_clear = True
            continue
        if not saw_clear:
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "LZW stream has no clear code")
        if code == _END:
            return _finish(data, bit_offset, output)
        phrase = _entry(code, table, next_code, previous)
        if len(output) + len(phrase) > limit:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder byte limit")
        output.extend(phrase)
        if previous and next_code <= _MAX_CODE:
            table[next_code] = previous + phrase[:1]
            next_code += 1
            if width < _MAX_WIDTH and next_code == (1 << width) - 1:
                width += 1
        previous = phrase
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing LZW end code")


def _inline_end_length(data: bytes, bit_offset: int) -> int:
    length = (bit_offset + _BITS_PER_BYTE - 1) // _BITS_PER_BYTE
    padding = length * _BITS_PER_BYTE - bit_offset
    if data[length - 1] & ((1 << padding) - 1):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "trailing LZW content data")
    return length


def inline_lzw_length(data: bytes, *, max_clear_codes: int) -> int:
    """Find the byte length of one self-terminating inline LZW stream."""
    bit_offset = 0
    next_code = _FIRST_DYNAMIC
    width = 9
    previous = False
    saw_clear = False
    clear_count = 0
    limit = min(len(data), _MAX_INLINE_ENCODED_BYTES)
    while bit_offset + width <= limit * _BITS_PER_BYTE:
        code, bit_offset = _read_code(data, bit_offset, width)
        if code == _CLEAR:
            clear_count += 1
            if clear_count > max_clear_codes:
                raise InspectionError(RejectionCode.RESOURCE_LIMIT, "LZW clear-code limit exceeded")
            next_code = _FIRST_DYNAMIC
            width = 9
            previous = False
            saw_clear = True
            continue
        if not saw_clear:
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "LZW stream has no clear code")
        if code == _END:
            return _inline_end_length(data, bit_offset)
        if previous and next_code <= _MAX_CODE:
            next_code += 1
            if width < _MAX_WIDTH and next_code == (1 << width) - 1:
                width += 1
        previous = True
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing LZW end code")


def _pack_codes(codes: Iterable[int]) -> bytes:
    output = bytearray()
    buffer = 0
    bits = 0
    width = 9
    next_code = _FIRST_DYNAMIC
    previous = False
    for code in codes:
        buffer = (buffer << width) | code
        bits += width
        while bits >= _BITS_PER_BYTE:
            bits -= _BITS_PER_BYTE
            output.append((buffer >> bits) & 255)
        buffer &= (1 << bits) - 1
        if code == _CLEAR:
            width = 9
            next_code = _FIRST_DYNAMIC
            previous = False
        elif code != _END:
            if previous and next_code <= _MAX_CODE:
                next_code += 1
                if width < _MAX_WIDTH and next_code == (1 << width) - 1:
                    width += 1
            previous = True
    if bits:
        output.append(buffer << (_BITS_PER_BYTE - bits))
    return bytes(output)


def _encode_codes(data: bytes, max_clear_codes: int) -> Iterator[int]:
    table = {bytes((value,)): value for value in range(_CLEAR)}
    yield _CLEAR
    next_code = _FIRST_DYNAMIC
    clear_count = 1
    current = b""
    for byte in data:
        candidate = current + bytes((byte,))
        if candidate in table:
            current = candidate
            continue
        yield table[current]
        if next_code <= _MAX_CODE:
            table[candidate] = next_code
            next_code += 1
        else:
            clear_count += 1
            if clear_count > max_clear_codes:
                raise InspectionError(RejectionCode.RESOURCE_LIMIT, "LZW clear-code limit exceeded")
            yield _CLEAR
            table = {bytes((value,)): value for value in range(_CLEAR)}
            next_code = _FIRST_DYNAMIC
        current = bytes((byte,))
    if current:
        yield table[current]
    yield _END


def encode_lzw(data: bytes, *, max_clear_codes: int) -> bytes:
    """Encode bytes as a default-early-change LZW stream."""
    return _pack_codes(_encode_codes(data, max_clear_codes))
