import re
from typing import Final

PDF_WHITESPACE: Final[bytes] = b"\x00\t\n\x0c\r "
PDF_DELIMITERS: Final[bytes] = PDF_WHITESPACE + b"()<>[]{}/%"
OBJECT_HEADER: Final[re.Pattern[bytes]] = re.compile(rb"(\d+)\s+(\d+)\s+obj\b")
# Some producers misspell or omit the final %%EOF; readers locate the last startxref anyway.
STARTXREF_TAIL: Final[re.Pattern[bytes]] = re.compile(
    rb"[" + re.escape(PDF_WHITESPACE) + rb"]*startxref\s+(\d+)(?:\s+(?:%%EOF|%EOF|EOF|%))?\s*"
)
_EOF_MARKER: Final[bytes] = b"%%EOF"
# Word boundaries keep text such as "object" in an appended web page from reading as PDF syntax.
_STRUCTURAL_TOKEN: Final[re.Pattern[bytes]] = re.compile(
    rb"(?<![A-Za-z])(?:obj|endobj|stream|endstream|xref|startxref|trailer)(?![A-Za-z])|%%EOF|%PDF"
)


def match_object_header(data: bytes | bytearray, offset: int) -> re.Match[bytes] | None:
    """Match an object header at an xref offset, after whitespace that readers skip."""
    while offset < len(data) and data[offset] in PDF_WHITESPACE:
        offset += 1
    return OBJECT_HEADER.match(data, offset)


def body_end(data: bytes, max_trailing_bytes: int) -> int | None:
    """Return where the PDF ends before inert trailing bytes, or None if the tail is unsafe."""
    marker = data.rfind(_EOF_MARKER)
    if marker < 0:
        # Without any %%EOF, the file must end at its final startxref and offset.
        return len(data) if final_startxref(data, len(data)) is not None else None
    end = marker + len(_EOF_MARKER)
    for eol in (b"\r\n", b"\n", b"\r"):
        if data.startswith(eol, end):
            end += len(eol)
            break
    tail = data[end:]
    if not tail.strip(PDF_WHITESPACE):
        return len(data)
    # Bytes appended after the final %%EOF, such as a download error page, are never parsed;
    # a tail that could be read as PDF structure is rejected instead.
    if len(tail) > max_trailing_bytes or _STRUCTURAL_TOKEN.search(tail):
        return None
    return end


def final_startxref(data: bytes | bytearray, end: int) -> int | None:
    """Return the offset named by the last startxref before `end`, if it ends the file there."""
    pointer = STARTXREF_TAIL.fullmatch(data, max(data.rfind(b"startxref", 0, end), 0), end)
    return None if pointer is None else int(pointer.group(1))


def first_free_object_number(data: bytes, declared_size: int, max_trailing_bytes: int) -> int:
    """Return the first object number a new revision may allocate."""
    end = body_end(data, max_trailing_bytes)
    xref_offset = None if end is None else final_startxref(data, end)
    if xref_offset is None:
        raise ValueError("final startxref is missing")
    if data.startswith(b"xref", xref_offset):
        return declared_size
    header = OBJECT_HEADER.match(data, xref_offset)
    if header is None or int(header.group(1)) > declared_size:
        raise ValueError("xref stream exceeds trailer size")
    # Quartz append mode numbers its xref stream /Size; skip it so the new one cannot reuse it.
    return max(declared_size, int(header.group(1)) + 1)
