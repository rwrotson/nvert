import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BytesIO
from threading import RLock
from typing import BinaryIO, Final, Literal

from pyhanko.pdf_utils import xref as pyhanko_xref
from pyhanko.pdf_utils.generic import DictionaryObject
from pyhanko.pdf_utils.misc import PdfStrictReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.pdf_utils.xref import XRefSection
from pypdf import PasswordType, PdfReader
from pypdf.generic import IndirectObject, StreamObject

from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import PARSER_ERRORS
from nvert.services.pdf.layout import body_end, final_startxref, match_object_header
from nvert.services.pdf.types import ObjectRef

_ORPHANED_GENERATION: Final[re.Pattern[str]] = re.compile(
    r"Object with id (\d+) has an orphaned generation: generation (\d+) "
)
_STARTXREF: Final[re.Pattern[bytes]] = re.compile(rb"startxref\s+(\d+)")
_XREF_TABLE: Final[re.Pattern[bytes]] = re.compile(rb"(?<![A-Za-z])xref[ \t]*[\r\n]+")
_SUBSECTION: Final[re.Pattern[bytes]] = re.compile(rb"[ \t]*(\d+)[ \t]+(\d+)[ \t]*[\r\n]+")
_ENTRY_LENGTH: Final[int] = 20
_SIZE_ENTRY: Final[re.Pattern[bytes]] = re.compile(rb"/Size\s+(\d+)")
_OPTIONAL_SPACE: Final[re.Pattern[bytes]] = re.compile(
    rb"[\x00\t\n\x0c\r ]+(?=/|>>|\]|\[|<<)|(?:(?<=<<)|(?<=\[))[\x00\t\n\x0c\r ]+"
)
_DEAD_ZERO_ENTRY: Final[bytes] = b"0000000000 65536 f"
_CHECK_FREED_REFS: Final[Callable[[int, XRefSection, list[XRefSection]], None]] = (
    pyhanko_xref._check_freed_refs
)  # wrapped by _tolerant_freed_refs
_XREF_READ_LOCK = RLock()
_PREV: Final[re.Pattern[bytes]] = re.compile(rb"/Prev\s+(\d+)\b")
_XREF_STM: Final[re.Pattern[bytes]] = re.compile(rb"/XRefStm\s+(\d+)\b")


def strict_pypdf_reader(source: bytes | BinaryIO, password: str = "") -> PdfReader:
    """Open a strict pypdf reader whose malformed-input failures are parser errors."""
    data = source if isinstance(source, bytes) else source.read()
    stream = BytesIO(_parsed_part(data))
    try:
        reader = PdfReader(stream, strict=True)
    except AttributeError as error:
        # pypdf dereferences some malformed trailers without checking their type.
        raise ValueError(f"malformed trailer: {error}") from error
    # Callers authenticate encryption with pyHanko first and pass the same password here.
    if reader.is_encrypted and reader.decrypt(password) == PasswordType.NOT_DECRYPTED:
        raise ValueError("cannot decrypt with the given password")
    return reader


def _table_entries(data: bytearray, start: int) -> tuple[list[tuple[int, int]], int]:
    """Return (object number, entry offset) pairs of one xref table and where it ends."""
    entries: list[tuple[int, int]] = []
    cursor = start
    while (subsection := _SUBSECTION.match(data, cursor)) is not None:
        first, count = int(subsection[1]), int(subsection[2])
        cursor = subsection.end()
        if count > (len(data) - cursor) // _ENTRY_LENGTH:
            return [], len(data) + 1
        for index in range(count):
            entries.append((first + index, cursor))
            cursor += _ENTRY_LENGTH
    return entries, cursor


def _trailer_span(data: bytearray, start: int) -> tuple[int, int] | None:
    """Return the byte range of the dictionary that a `trailer` keyword at `start` opens."""
    cursor = start + len(b"trailer")
    while cursor < len(data) and data[cursor] in b"\x00\t\n\x0c\r ":
        cursor += 1
    return _dictionary_span(data, cursor)


def _dictionary_span(data: bytearray, cursor: int) -> tuple[int, int] | None:
    """Return the byte range of a direct dictionary."""
    if not data.startswith(b"<<", cursor):
        return None
    depth, index = 0, cursor
    while index < len(data) - 1:
        if data[index : index + 2] == b"<<":
            depth, index = depth + 1, index + 2
        elif data[index : index + 2] == b">>":
            depth, index = depth - 1, index + 2
            if depth == 0:
                return cursor, index
        else:
            index += 1
    return None


def _xref_links(data: bytearray, offset: int) -> tuple[bool, tuple[int, ...]]:
    table = _XREF_TABLE.match(data, offset)
    if table is not None:
        entries, end = _table_entries(data, table.end())
        if not entries or end > len(data):
            return False, ()
        trailer = data.find(b"trailer", end)
        span = (
            _trailer_span(data, trailer)
            if trailer >= 0 and not bytes(data[end:trailer]).strip()
            else None
        )
    else:
        header = match_object_header(data, offset)
        if header is None:
            return False, ()
        start = data.find(b"<<", header.end())
        span = _dictionary_span(data, start) if start >= 0 else None
    if span is None:
        return False, ()
    dictionary = data[span[0] : span[1]]
    patterns = (_PREV, _XREF_STM) if table is not None else (_PREV,)
    return table is not None, tuple(
        int(match[1]) for pattern in patterns if (match := pattern.search(dictionary))
    )


def _xref_tables(data: bytearray) -> Iterator[int]:
    """Visit classic xref tables reachable from the final revision."""
    pending = [final_startxref(data, len(data))]
    seen: set[int] = set()
    while pending:
        offset = pending.pop()
        if offset is None or offset in seen or offset < 0 or offset >= len(data):
            continue
        seen.add(offset)
        is_table, links = _xref_links(data, offset)
        pending.extend(links)
        if is_table:
            yield offset


def _raise_trailer_size(data: bytearray, table_end: int, highest: int) -> None:
    """Raise a trailer /Size below the table's highest object number, in the same byte length."""
    keyword = data.find(b"trailer", table_end)
    if keyword < 0 or bytes(data[table_end:keyword]).strip(b"\x00\t\n\x0c\r "):
        return
    span = _trailer_span(data, keyword)
    if span is None:
        return
    original = bytes(data[span[0] : span[1]])
    size = _SIZE_ENTRY.search(original)
    if size is None or int(size[1]) > highest or b"(" in original:
        return
    rewritten = original[: size.start()] + b"/Size " + str(highest + 1).encode()
    rewritten += original[size.end() :]
    # Whitespace before a name or a closing delimiter and after an opening one is optional, so the
    # dictionary can shrink to make room; padding before >> keeps every later offset in place.
    rewritten = _OPTIONAL_SPACE.sub(b"", rewritten)
    if len(rewritten) > len(original):
        return
    data[span[0] : span[1]] = rewritten[:-2] + b" " * (len(original) - len(rewritten)) + b">>"


def _parsed_part(source: bytes) -> bytes:
    """Return the bytes up to the final %%EOF line, adding a missing marker after startxref.

    Inert bytes appended after %%EOF and a misspelled or missing marker are accepted by
    `layout.body_end`; readers that look for %%EOF near the end parse this prefix instead, which
    keeps every offset in place.
    """
    end = body_end(source, len(source))
    if end is None:
        return source
    parsed = source[:end]
    pointer = parsed.rfind(b"startxref")
    if parsed.rfind(b"%%EOF") < pointer:
        # Drop a misspelled marker such as %EOF after the offset and write the standard one.
        number = _STARTXREF.match(parsed, pointer)
        parsed = (parsed[: number.end()] if number is not None else parsed) + b"\n%%EOF\n"
    return parsed


def normalized_for_strict_parsing(source: bytes) -> bytes:
    """Correct benign classic xref quirks that readers accept, without moving any byte.

    Entry 0 written as generation 65536 and a trailer /Size below the table's highest object
    number are rewritten in place; every other strict check still applies to the result.
    """
    data = bytearray(_parsed_part(source))
    for table_offset in _xref_tables(data):
        table = _XREF_TABLE.match(data, table_offset)
        if table is None:
            continue
        entries, end = _table_entries(data, table.end())
        if not entries or end > len(data):
            continue
        for number, entry_offset in entries:
            if number == 0 and bytes(data[entry_offset : entry_offset + 18]) == _DEAD_ZERO_ENTRY:
                data[entry_offset + 11 : entry_offset + 16] = b"65535"
        _raise_trailer_size(data, end, max(number for number, _ in entries))
    return bytes(data)


def _later_dead_frees_as_generation_one(
    ix: int, section: XRefSection, all_sections: list[XRefSection]
) -> None:
    # Acrobat frees objects with next generation 0 in later revisions too; pyHanko accepts that
    # only in an initial revision. Generation 1 is the only next generation a later reuse can
    # carry, so reusing such a number with generation 0 still fails the original check.
    if ix:
        freed = section.xref_data.freed
        for number, generation in list(freed.items()):
            if generation == 0:
                freed[number] = 1
    _CHECK_FREED_REFS(ix, section, all_sections)


@contextmanager
def _tolerant_freed_refs() -> Iterator[None]:
    with _XREF_READ_LOCK:
        previous = pyhanko_xref._check_freed_refs
        pyhanko_xref._check_freed_refs = _later_dead_frees_as_generation_one
        try:
            yield
        finally:
            pyhanko_xref._check_freed_refs = previous


def latest_trailer(reader: PdfFileReader) -> DictionaryObject:
    """Return the final revision's own trailer, without keys pyHanko inherits from earlier ones."""
    # pyHanko keeps parsed trailers newest first; its public trailer view merges all of them.
    return reader.trailer._trailer_revisions[0]


def _references_use(data: bytes, ref: ObjectRef) -> bool:
    """Report whether every indirect reference to the object number names its generation."""
    pattern = re.compile(rb"(?<![\d.])%d\s+(\d+)\s+R(?![A-Za-z0-9])" % ref.number)
    return all(int(match[1]) == ref.generation for match in pattern.finditer(data))


def _misnumbered_table(data: bytes) -> bool:
    """Report a classic table whose first in-use entry points at an object of another number.

    pypdf renumbers such a table and MuPDF repairs it another way, so an apparent orphaned
    generation in it can stem from the shifted numbers rather than from the producer.
    """
    buffer = bytearray(data)
    for table_offset in _xref_tables(buffer):
        table = _XREF_TABLE.match(buffer, table_offset)
        if table is None:
            continue
        entries, end = _table_entries(buffer, table.end())
        if end > len(data):
            return True
        for number, entry_offset in entries:
            entry = data[entry_offset : entry_offset + 18]
            if not entry.endswith(b" n"):
                continue
            header = match_object_header(data, int(entry[:10]))
            if header is None or int(header[1]) != number:
                return True
            break
    return False


def _in_other_generation(reader: PdfReader, ref: ObjectRef) -> bool:
    # A number live in two generations resolves differently in readers that match generations
    # and in readers, such as MuPDF, that take the newest definition.
    return any(
        ref.number in entries
        for generation, entries in reader.xref.items()
        if generation != ref.generation
    )


def _higher_generation_kind(
    reader: PdfReader, data: bytes, ref: ObjectRef, at_startxref: bool
) -> Literal["xref", "object"] | None:
    """Classify a higher-generation entry as a self-declared xref stream, a safe object, or None."""
    if _in_other_generation(reader, ref):
        return None
    value = reader.get_object(IndirectObject(ref.number, ref.generation, reader))
    if isinstance(value, StreamObject) and resolved_get(value, "/Type") == "/XRef":
        return "xref" if at_startxref else None
    return "object" if value is not None and _references_use(data, ref) else None


def _higher_generations(data: bytes, password: str) -> tuple[ObjectRef, ...] | None:
    """Return self-declared xref streams if every higher-generation entry is safe, else None.

    PDFTron lists its xref stream `N 1 obj` without a prior free entry. Other producers write a
    regular object at generation 1 the same way; it is accepted when it parses and every
    reference to its number names that generation, so no reader can resolve another one.
    """
    if _misnumbered_table(data):
        return None
    try:
        reader = strict_pypdf_reader(data, password)
        sections = {int(match[1]) for match in _STARTXREF.finditer(data)}
        streams = []
        for generation, entries in reader.xref.items():
            for number, offset in entries.items() if generation else ():
                ref = ObjectRef(number, generation)
                kind = _higher_generation_kind(reader, data, ref, offset in sections)
                if kind is None:
                    return None
                if kind == "xref":
                    streams.append(ref)
    except PARSER_ERRORS:
        return None
    return tuple(sorted(streams, key=lambda ref: (ref.number, ref.generation)))


def strict_pyhanko_reader(
    stream: BytesIO, password: str = ""
) -> tuple[PdfFileReader, tuple[ObjectRef, ...]]:
    """Open a strict pyHanko reader that tolerates only byte-checked benign xref quirks."""
    # PDFTron writes its xref stream as `N 1 obj` and lists it under generation 1 without a prior
    # free entry. pyHanko rejects that orphaned generation in a consistency check that runs after
    # every xref section was parsed strictly; only then is the reader reopened without the check,
    # and restoring `strict` keeps every later object read strict.
    stream = BytesIO(normalized_for_strict_parsing(stream.getvalue()))
    try:
        with _tolerant_freed_refs():
            return PdfFileReader(stream, strict=True), ()
    except PdfStrictReadError as error:
        match = _ORPHANED_GENERATION.match(str(error))
        declared = _higher_generations(stream.getvalue(), password) if match else None
        if declared is None:
            raise
    stream.seek(0)
    reader = PdfFileReader(stream, strict=False)
    reader.strict = True
    return reader, declared
