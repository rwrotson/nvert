from collections.abc import Callable, Iterator, Sequence
from typing import Final

_BITS_PER_BYTE: Final[int] = 8


def row_bytes(width: int, bits: int) -> int:
    """Return the byte length of one packed single-component sample row."""
    return (width * bits + _BITS_PER_BYTE - 1) // _BITS_PER_BYTE


def _positions(length: int, bits: int, width: int) -> Iterator[tuple[int, int]]:
    stride = row_bytes(width, bits)
    for row in range(length // stride):
        for bit in range(0, width * bits, bits):
            yield row * stride + bit // _BITS_PER_BYTE, _BITS_PER_BYTE - bits - bit % _BITS_PER_BYTE


def unpack_codes(data: bytes, bits: int, width: int) -> list[int]:
    """Return every packed sample code of complete rows, ignoring row padding."""
    mask = (1 << bits) - 1
    return [(data[offset] >> shift) & mask for offset, shift in _positions(len(data), bits, width)]


def map_packed(data: bytes, bits: int, width: int, replace: Callable[[int], int]) -> bytes:
    """Replace every packed sample code through a per-code mapping, keeping row padding bits."""
    mask = (1 << bits) - 1
    replacements: dict[int, int] = {}
    updated = bytearray(data)
    for offset, shift in _positions(len(data), bits, width):
        code = (data[offset] >> shift) & mask
        if code not in replacements:
            replacements[code] = replace(code)
        updated[offset] = (updated[offset] & ~(mask << shift)) | (replacements[code] << shift)
    return bytes(updated)


def color_key_preserved(
    before: Sequence[int],
    after: Sequence[int],
    channels: int,
    ranges: tuple[tuple[int, int], ...],
) -> bool:
    """Report whether every pixel keeps its color-key masking state."""
    for offset in range(0, len(before), channels):
        masked_before = all(
            low <= before[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        masked_after = all(
            low <= after[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        if masked_before != masked_after:
            return False
    return True
