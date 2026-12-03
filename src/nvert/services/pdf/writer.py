import hashlib
import re
from collections.abc import Buffer, Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import BinaryIO, Final, final, override

import pikepdf
from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.pdf_utils.xref import TrailerDictionary
from pypdf.generic import IndirectObject, NumberObject, StreamObject

from nvert.services.pdf.crypt import authenticate
from nvert.services.pdf.decode import IndependentContentDecoder, check_decoded_page_output
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import (
    InspectionError,
    RejectionCode,
    WriterError,
    parser_errors_as,
)
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.layout import (
    PDF_DELIMITERS,
    PDF_WHITESPACE,
    first_free_object_number,
    match_object_header,
)
from nvert.services.pdf.patches import apply_content_patches
from nvert.services.pdf.readers import latest_trailer, strict_pyhanko_reader
from nvert.services.pdf.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    PageCanvas,
    ResourceCopy,
    ResourceIsolation,
    SourceSpan,
    StreamClone,
)

type _RawEntries = tuple[tuple[bytes, bytes], ...]
type _Edit = tuple[ObjectRef, _RawEntries, bytes]
# Entries the writer sets for each new revision, plus pyHanko's xref stream entries.
_REVISION_TRAILER_KEYS: Final[frozenset[str]] = (
    frozenset({"/Prev", "/Size", "/ID"}) | TrailerDictionary.non_trailer_keys
)


@final
class _BoundedRevisionOutput(BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit

    @override
    def write(self, data: Buffer) -> int:
        if self.tell() + memoryview(data).nbytes > self._limit:
            raise WriterError(RejectionCode.RESOURCE_LIMIT, "revision output exceeds byte limit")
        return super().write(data)


def _after_literal_string(data: bytes, start: int) -> int:
    depth = 1
    cursor = start + 1
    while cursor < len(data) and depth:
        char = data[cursor]
        if char == ord("\\"):
            cursor += 2
            continue
        if char == ord("("):
            depth += 1
        elif char == ord(")"):
            depth -= 1
        cursor += 1
    return cursor


def _after_ignored_token(data: bytes, cursor: int) -> int | None:
    char = data[cursor]
    if char == ord("%"):
        cursor += 1
        while cursor < len(data) and data[cursor] not in b"\r\n":
            cursor += 1
        return cursor
    if char == ord("("):
        return _after_literal_string(data, cursor)
    if char == ord("<") and not data.startswith(b"<<", cursor):
        close = data.find(b">", cursor + 1)
        return close + 1 if close >= 0 else len(data)
    if char == ord("/"):
        cursor += 1
        while cursor < len(data) and data[cursor] not in PDF_DELIMITERS:
            cursor += 1
        return cursor
    return None


def _after_pdf_word(data: bytes, cursor: int) -> int:
    cursor += 1
    while cursor < len(data) and data[cursor] not in PDF_DELIMITERS:
        cursor += 1
    return cursor


_REFERENCE: Final[re.Pattern[bytes]] = re.compile(
    rb"\d+[\x00\t\n\x0c\r ]+\d+[\x00\t\n\x0c\r ]+R(?=[\x00\t\n\x0c\r ()<>\[\]{}/%]|\Z)"
)
_NAME_ESCAPE: Final[re.Pattern[bytes]] = re.compile(rb"#([0-9A-Fa-f]{2})")
# Entries the writer sets for the re-encoded stream data.
_ENCODING_KEYS: Final[frozenset[bytes]] = frozenset({b"/Length", b"/Filter", b"/DecodeParms"})


def _skip_space(data: bytes, cursor: int) -> int:
    while cursor < len(data):
        if data[cursor] in PDF_WHITESPACE:
            cursor += 1
        elif data[cursor] == ord("%"):
            cursor = _after_ignored_token(data, cursor) or cursor + 1
        else:
            break
    return cursor


def _after_composite(data: bytes, cursor: int, opening: bytes, closing: bytes) -> int:
    depth = 0
    while cursor < len(data):
        ignored = _after_ignored_token(data, cursor) if not data.startswith(b"<<", cursor) else None
        if ignored is not None:
            cursor = ignored
        elif data.startswith(opening, cursor):
            depth += 1
            cursor += len(opening)
        elif data.startswith(closing, cursor):
            depth -= 1
            cursor += len(closing)
            if depth == 0:
                return cursor
        elif data.startswith(b"<<", cursor):
            # A nested dictionary opening is not the start of a hex string.
            cursor += 2
        else:
            cursor += 1
    raise _malformed("unterminated dictionary or array")


def _after_value(data: bytes, cursor: int) -> int:
    if data.startswith(b"<<", cursor):
        return _after_composite(data, cursor, b"<<", b">>")
    if data.startswith(b"[", cursor):
        return _after_composite(data, cursor, b"[", b"]")
    ignored = _after_ignored_token(data, cursor)
    if ignored is not None:
        return ignored
    reference = _REFERENCE.match(data, cursor)
    return reference.end() if reference is not None else _after_pdf_word(data, cursor)


def _referenced_value(snapshot: _SourceSnapshot, raw: bytes) -> bytes:
    """Return the raw value bytes, following one indirect reference."""
    reference = _REFERENCE_VALUE.fullmatch(raw.strip())
    if reference is None:
        return raw
    data, cursor = _raw_object(
        snapshot, ObjectRef(int(reference.group(1)), int(reference.group(2)))
    )
    cursor = _skip_space(data, cursor)
    return data[cursor : _after_value(data, cursor)]


def _raw_array_items(raw: bytes) -> tuple[bytes, ...]:
    """Return the exact bytes of each item of a direct array."""
    cursor = _skip_space(raw, 0)
    if not raw.startswith(b"[", cursor):
        raise _malformed("array is missing")
    cursor += 1
    items: list[bytes] = []
    while True:
        cursor = _skip_space(raw, cursor)
        if raw.startswith(b"]", cursor):
            return tuple(items)
        if cursor >= len(raw):
            raise _malformed("unterminated array")
        end = _after_value(raw, cursor)
        items.append(raw[cursor:end])
        cursor = end


def _raw_dictionary_entries(data: bytes, offset: int) -> _RawEntries:
    """Return the exact key and value bytes of the stream dictionary of an object at offset."""
    header = match_object_header(data, offset)
    if header is None:
        raise _malformed("stream object header is missing")
    return _raw_entries_at(data, header.end())


def _raw_entries_at(data: bytes, cursor: int) -> _RawEntries:
    """Return the exact key and value bytes of the dictionary that starts at cursor."""
    cursor = _skip_space(data, cursor)
    if not data.startswith(b"<<", cursor):
        raise _malformed("dictionary is missing")
    cursor += 2
    entries: list[tuple[bytes, bytes]] = []
    while True:
        cursor = _skip_space(data, cursor)
        if data.startswith(b">>", cursor):
            return tuple(entries)
        if cursor >= len(data) or data[cursor] != ord("/"):
            raise _malformed("stream dictionary key is not a name")
        key_end = _after_pdf_word(data, cursor)
        value_start = _skip_space(data, key_end)
        value_end = _after_value(data, value_start)
        entries.append((data[cursor:key_end], data[value_start:value_end]))
        cursor = value_end


def _name_text(raw: bytes) -> str:
    return _NAME_ESCAPE.sub(lambda match: bytes.fromhex(match.group(1).decode()), raw).decode(
        "latin-1"
    )


@final
class _RawName(generic.NameObject):
    """Write a dictionary key with its original spelling."""

    raw: bytes

    @override
    def write_to_stream(
        self,
        stream: BinaryIO,
        handler: object = None,
        container_ref: object = None,
    ) -> None:
        stream.write(self.raw)


@final
class _RawValue(generic.PdfObject):
    """Write a dictionary value with its original bytes, keeping number spellings exact."""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    @override
    def write_to_stream(
        self,
        stream: BinaryIO,
        handler: object = None,
        container_ref: object = None,
    ) -> None:
        stream.write(self.raw)


def _raw_dict(entries: _RawEntries, changes: Mapping[str, bytes]) -> bytes:
    """Serialize raw entries as a direct dictionary, replacing or adding the named values."""
    seen: set[str] = set()
    values = []
    for key, original in entries:
        name = _name_text(key)
        values.append(key + b" " + changes.get(name, original))
        seen.add(name)
    values.extend(
        name.encode("latin-1") + b" " + value for name, value in changes.items() if name not in seen
    )
    return b"<< " + b" ".join(values) + b" >>"


def _raw_name(raw: bytes) -> _RawName:
    name = _RawName(_name_text(raw))
    name.raw = raw
    return name


@final
class _PreservationWriter(IncrementalPdfFileWriter):
    output_version = (1, 0)

    def __init__(
        self, stream: BytesIO, reader: PdfFileReader, next_number: int | None = None
    ) -> None:
        super().__init__(stream, prev=reader)
        if next_number is None:
            next_number = int(reader.trailer["/Size"])
        # pyHanko expects the last allocated ID, not the next free one.
        self._lastobj_id = next_number - 1

    @override
    def _update_meta(self) -> None:
        pass

    @override
    def _populate_trailer(self, trailer: generic.DictionaryObject) -> None:
        super()._populate_trailer(trailer)  # type: ignore[no-untyped-call]
        # pyHanko and pypdf inherit keys from earlier trailers, but qpdf reads only the last one.
        # Repeating only the last trailer's keys keeps every reader's view unchanged.
        latest = latest_trailer(self.prev)
        for key in trailer.keys() - latest.keys() - _REVISION_TRAILER_KEYS:
            del trailer[key]
        if not self.stream_xrefs:
            # pyHanko drops cross-reference stream keys, but a table trailer keeps them as data.
            for key in latest.keys() & (TrailerDictionary.non_trailer_keys - {"/XRefStm"}):
                trailer[generic.NameObject(key)] = latest.raw_get(key)

    @override
    def _write_header(self, stream: BinaryIO) -> None:
        super()._write_header(stream)  # type: ignore[no-untyped-call]
        # An object header must follow a delimiter; the source may end in trailing bytes.
        if not self.input_stream.getvalue().endswith((b"\n", b"\r")):
            stream.write(b"\n")


def _validate_source_layout(source: bytes, declared_size: int, policy: InspectionPolicy) -> int:
    """Return the first object number free for a new revision."""
    try:
        return first_free_object_number(source, declared_size, policy.max_trailing_bytes)
    except ValueError as error:
        raise WriterError(RejectionCode.MALFORMED_INPUT, str(error)) from error


def _malformed(message: str) -> WriterError:
    return WriterError(RejectionCode.MALFORMED_INPUT, message)


@final
@dataclass(frozen=True, slots=True)
class _SourceSnapshot:
    data: bytes
    stream: BytesIO
    reader: PdfFileReader
    next_number: int
    decoder: IndependentContentDecoder
    inventory: DocumentInventory
    # Page Contents, Form, Type 3 glyph, and appearance streams: the content a plan may edit.
    content_streams: frozenset[ObjectRef]
    policy: InspectionPolicy
    reachable: frozenset[ObjectRef]
    pages: frozenset[ObjectRef]
    # Form XObjects: the only streams a clone may copy or a resource copy may belong to.
    forms: frozenset[ObjectRef]


def _require_qpdf_source(source: bytes, password: str) -> None:
    """Reject a source that qpdf, the verifier's reader, cannot open."""
    # pikepdf reports unmapped qpdf C++ exceptions, such as std::bad_cast, as RuntimeError.
    with (
        parser_errors_as(_malformed, (RuntimeError,)),
        pikepdf.open(BytesIO(source), password=password),
    ):
        pass


def _open_source(
    source: bytes,
    expected_sha256: str,
    policy: InspectionPolicy,
    *,
    source_inventory: DocumentInventory | None = None,
) -> _SourceSnapshot:
    if hashlib.sha256(source).hexdigest() != expected_sha256:
        raise WriterError(RejectionCode.SOURCE_CHANGED, "source hash changed")
    input_stream = BytesIO(source)
    reader, _ = strict_pyhanko_reader(input_stream, policy.password)
    # A document that opens with the policy password is edited like an unencrypted one;
    # pyHanko encrypts the new revision with the document's key.
    try:
        authenticate(reader, policy.password)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    _require_qpdf_source(source, policy.password)
    next_number = _validate_source_layout(source, int(reader.trailer["/Size"]), policy)
    try:
        inventory = (
            source_inventory if source_inventory is not None else inspect_bytes(source, policy)
        )
        decoder = IndependentContentDecoder(source, inventory, policy=policy)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    return _SourceSnapshot(
        data=source,
        stream=input_stream,
        reader=reader,
        next_number=next_number,
        decoder=decoder,
        inventory=inventory,
        content_streams=frozenset(
            {ref for contents in inventory.page_contents for ref in contents.streams}
            | {item.stream for item in inventory.resource_streams}
            | set(inventory.glyph_streams)
            | {
                use.stream
                for page in inventory.page_annotations
                for annotation in page.annotations
                for use in annotation.appearances
            }
        ),
        policy=policy,
        reachable=frozenset(inventory.reachable_refs),
        pages=frozenset(inventory.page_refs),
        forms=frozenset(item.stream for item in inventory.resource_streams if item.kind == "form"),
    )


def _read_content(snapshot: _SourceSnapshot, ref: ObjectRef) -> tuple[_RawEntries, bytes]:
    if ref not in snapshot.content_streams:
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a content stream")
    # pyHanko leaves these PDF object and writer methods untyped.
    obj_ref = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, snapshot.reader
    )
    original = obj_ref.get_object()  # type: ignore[no-untyped-call]
    if not isinstance(original, generic.StreamObject):
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a stream")
    xref_offset = snapshot.decoder.reader.xref[ref.generation][ref.number]
    entries = _raw_dictionary_entries(snapshot.data, xref_offset)
    if len(entries) != len(original):
        raise WriterError(RejectionCode.PARSER_DISAGREEMENT, "stream dictionary entries differ")
    try:
        decoded = snapshot.decoder.decode_stream(ref)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    return entries, decoded


def _check_page_output(snapshot: _SourceSnapshot, edits: Sequence[_Edit]) -> None:
    try:
        check_decoded_page_output(
            snapshot.inventory,
            snapshot.decoder,
            {ref for ref, _, _ in edits},
            {ref: updated for ref, _, updated in edits},
            snapshot.policy,
        )
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error


def _reference(ref: ObjectRef) -> _RawValue:
    return _RawValue(b"%d %d R" % (ref.number, ref.generation))


def _raw_dictionary(
    entries: _RawEntries,
    replaced: Mapping[str, generic.PdfObject] | None = None,
    *,
    preserve_encoding: bool = False,
) -> generic.DictionaryObject:
    """Copy raw entries, replacing or adding the named ones."""
    replaced = replaced or {}
    excluded = {b"/Length"} if preserve_encoding else _ENCODING_KEYS
    result: dict[generic.NameObject, generic.PdfObject] = {
        _raw_name(key): replaced.get(_name_text(key), _RawValue(value))
        for key, value in entries
        if _name_text(key).encode("latin-1") not in excluded
    }
    present = {_name_text(key) for key, _ in entries}
    for name, value in replaced.items():
        if name not in present:
            result[generic.NameObject(name)] = value
    return generic.DictionaryObject(result)  # type: ignore[no-untyped-call]


def _replacement_stream(
    entries: _RawEntries, updated: bytes, replaced: Mapping[str, generic.PdfObject] | None = None
) -> generic.StreamObject:
    # A replacement keeps its number, so even encrypted string values stay valid byte for byte;
    # the planner never clones objects of an encrypted document.
    replacement = generic.StreamObject(
        dict_data=_raw_dictionary(entries, replaced), stream_data=updated
    )
    replacement.compress()  # type: ignore[no-untyped-call]
    return replacement


_REFERENCE_VALUE: Final[re.Pattern[bytes]] = re.compile(
    rb"(\d+)[\x00\t\n\x0c\r ]+(\d+)[\x00\t\n\x0c\r ]+R\Z"
)


def _object_stream_offset(snapshot: _SourceSnapshot, ref: ObjectRef) -> tuple[bytes, int]:
    container, index = snapshot.decoder.reader.xref_objStm[ref.number]
    stream = snapshot.decoder.reader.get_object(container)
    if not isinstance(stream, StreamObject):
        raise _malformed("object stream is not a stream")
    first_value = resolved_get(stream, "/First")
    if not isinstance(first_value, NumberObject):
        raise _malformed("object stream has no /First")
    data = stream.get_data()
    first = int(first_value)
    header = data[:first].split()
    if len(header) < 2 * index + 2 or int(header[2 * index]) != ref.number:
        raise _malformed("object stream index differs")
    return data, first + int(header[2 * index + 1])


def _raw_object(snapshot: _SourceSnapshot, ref: ObjectRef) -> tuple[bytes, int]:
    """Return the bytes that hold an object's value and where the value starts."""
    if ref.generation == 0 and ref.number in snapshot.decoder.reader.xref_objStm:
        return _object_stream_offset(snapshot, ref)
    offset = snapshot.decoder.reader.xref.get(ref.generation, {}).get(ref.number)
    header = None if offset is None else match_object_header(snapshot.data, offset)
    if header is None or (int(header.group(1)), int(header.group(2))) != (
        ref.number,
        ref.generation,
    ):
        raise _malformed("object header is missing")
    return snapshot.data, header.end()


def _dictionary_entries(snapshot: _SourceSnapshot, data: bytes, cursor: int) -> _RawEntries:
    """Return raw entries of a direct dictionary at cursor or of the dictionary it references."""
    cursor = _skip_space(data, cursor)
    reference = _REFERENCE.match(data, cursor)
    if reference is not None:
        target = _REFERENCE_VALUE.match(reference.group())
        if target is None:  # pragma: no cover - _REFERENCE guarantees the shape
            raise _malformed("reference is malformed")
        data, cursor = _raw_object(snapshot, ObjectRef(int(target.group(1)), int(target.group(2))))
        cursor = _skip_space(data, cursor)
    return _raw_entries_at(data, cursor)


def _entry(entries: _RawEntries, name: str) -> bytes | None:
    return next((value for key, value in entries if _name_text(key) == name), None)


def _object_entries(snapshot: _SourceSnapshot, ref: ObjectRef) -> _RawEntries:
    return _dictionary_entries(snapshot, *_raw_object(snapshot, ref))


def _inherited_resources(snapshot: _SourceSnapshot, page: ObjectRef) -> bytes | None:
    """Return the raw /Resources value a page has or inherits through /Parent."""
    node, seen = page, set()
    while node not in seen:
        seen.add(node)
        entries = _object_entries(snapshot, node)
        resources = _entry(entries, "/Resources")
        if resources is not None:
            return resources
        parent = _entry(entries, "/Parent")
        target = None if parent is None else _REFERENCE_VALUE.match(parent)
        if target is None:
            return None
        node = ObjectRef(int(target.group(1)), int(target.group(2)))
    return None


def _owner_resources(snapshot: _SourceSnapshot, owner: ObjectRef) -> _RawEntries:
    """Return the raw entries of a page's effective or a Form's own resource dictionary."""
    if owner in snapshot.forms or (
        owner in snapshot.content_streams and owner not in snapshot.pages
    ):
        resources = _entry(_object_entries(snapshot, owner), "/Resources")
    elif owner in snapshot.pages:
        resources = _inherited_resources(snapshot, owner)
    else:
        raise WriterError(RejectionCode.INVALID_PLAN, "resource owner is not a page or Form")
    if resources is None:
        raise WriterError(RejectionCode.INVALID_PLAN, "resource owner has no resources")
    return _dictionary_entries(snapshot, resources, 0)


def _resource_copy(
    snapshot: _SourceSnapshot,
    copy: ResourceCopy,
    resource_revisions: dict[ObjectRef, bytes] | None = None,
) -> generic.DictionaryObject:
    revised = (resource_revisions or {}).get(copy.owner)
    entries = (
        _dictionary_entries(snapshot, revised, 0)
        if revised is not None
        else _owner_resources(snapshot, copy.owner)
    )
    replaced: dict[str, generic.PdfObject] = {}
    for category_name, bindings in (
        ("/XObject", {name: _reference(ref) for name, ref in copy.bindings}),
        ("/Shading", {name: _RawValue(value) for name, value in copy.shadings}),
    ):
        if not bindings:
            continue
        raw = _entry(entries, category_name)
        if raw is None:
            raise WriterError(RejectionCode.INVALID_PLAN, "resource copy has no category")
        names = _dictionary_entries(snapshot, raw, 0)
        if len(bindings) != len(
            copy.bindings if category_name == "/XObject" else copy.shadings
        ) or not bindings.keys() <= {_name_text(key) for key, _ in names}:
            raise WriterError(RejectionCode.INVALID_PLAN, "resource copy rebinds an unknown name")
        replaced[category_name] = _raw_dictionary(names, bindings)
    return _raw_dictionary(entries, replaced)


type _Objects = list[tuple[ObjectRef, generic.PdfObject]]


def _clone_stream(snapshot: _SourceSnapshot, clone: StreamClone) -> generic.StreamObject:
    if clone.source not in snapshot.forms:
        raise WriterError(RejectionCode.INVALID_PLAN, "clone source is not a Form")
    entries, decoded = _read_content(snapshot, clone.source)
    updated = apply_content_patches(
        decoded, clone.source, clone.decoded_sha256, clone.patches, policy=snapshot.policy
    )
    replaced = {"/Resources": _reference(clone.resources)} if clone.resources else None
    return _replacement_stream(entries, updated, replaced)


def _contents_value(snapshot: _SourceSnapshot, page_index: int, canvas: ObjectRef) -> _RawValue:
    """Return a /Contents value that runs the canvas, then the original streams in order."""
    contents = snapshot.inventory.page_contents[page_index]
    if contents.form == "absent":
        return _reference(canvas)
    refs = (canvas, *contents.streams)
    return _RawValue(b"[" + b" ".join(b"%d %d R" % (r.number, r.generation) for r in refs) + b"]")


def _page_updates(
    snapshot: _SourceSnapshot, isolation: ResourceIsolation, canvases: Sequence[PageCanvas]
) -> _Objects:
    """Replace each changed page dictionary once with its new /Resources and /Contents."""
    copies = {copy.new for copy in isolation.copies}
    pages = snapshot.inventory.page_refs
    page_indexes = {page: index for index, page in enumerate(pages)}
    changes: dict[ObjectRef, dict[str, generic.PdfObject]] = {}
    for update in isolation.updates:
        if update.page not in page_indexes or update.resources not in copies:
            raise WriterError(RejectionCode.INVALID_PLAN, "resource update is not a planned page")
        if "/Resources" in changes.setdefault(update.page, {}):
            raise WriterError(RejectionCode.INVALID_PLAN, "resource update repeats a page")
        changes[update.page]["/Resources"] = _reference(update.resources)
    for canvas in canvases:
        if canvas.page not in page_indexes:
            raise WriterError(RejectionCode.INVALID_PLAN, "canvas is not on a page")
        if "/Contents" in changes.setdefault(canvas.page, {}):
            raise WriterError(RejectionCode.INVALID_PLAN, "canvas repeats a page")
        index = page_indexes[canvas.page]
        changes[canvas.page]["/Contents"] = _contents_value(snapshot, index, canvas.stream)
    revised: list[tuple[ObjectRef, generic.PdfObject]] = []
    for page, replaced in changes.items():
        entries = _object_entries(snapshot, page)
        raw_values = {
            _name_text(key): value for key, value in entries if _name_text(key) not in replaced
        }
        strings = _stream_object_strings(snapshot, page, raw_values)
        revised.append((page, _raw_dictionary(entries, {**strings, **replaced})))
    return revised


def _canvas_stream(canvas: PageCanvas) -> generic.StreamObject:
    # pyHanko writes /Length and encrypts the data with the document key when needed.
    return generic.StreamObject(stream_data=canvas.content)


def _new_objects(
    snapshot: _SourceSnapshot,
    isolation: ResourceIsolation,
    canvases: Sequence[PageCanvas],
    object_revisions: Sequence[ObjectRevision] = (),
) -> tuple[_Objects, _Objects]:
    """Build the new objects in allocation order and the updated page dictionaries."""
    if not isolation.empty and snapshot.inventory.encrypted:
        raise WriterError(RejectionCode.INVALID_PLAN, "isolation in an encrypted document")
    refs = [*isolation.new_refs, *(canvas.stream for canvas in canvases)]
    expected = [ObjectRef(snapshot.next_number + i, 0) for i in range(len(refs))]
    if refs != expected:
        raise WriterError(RejectionCode.INVALID_PLAN, "new object numbers differ from the plan")
    created: dict[ObjectRef, generic.PdfObject] = {}
    resource_revisions = {
        revision.ref: revision.entries[0][1]
        for revision in object_revisions
        if len(revision.entries) == 1 and revision.entries[0][0] == "/Resources"
    }
    for clone in isolation.clones:
        created[clone.new] = _clone_stream(snapshot, clone)
    for copy in isolation.copies:
        created[copy.new] = _resource_copy(snapshot, copy, resource_revisions)
    for canvas in canvases:
        created[canvas.stream] = _canvas_stream(canvas)
    return [(ref, created[ref]) for ref in refs], _page_updates(snapshot, isolation, canvases)


def _revised_stream(
    snapshot: _SourceSnapshot,
    revision: ObjectRevision,
    original: StreamObject,
    entries: _RawEntries,
    replacement: Mapping[str, generic.PdfObject],
) -> generic.StreamObject:
    if revision.decoded is None and revision.decoded_sha256 is None:
        if resolved_get(original, "/Subtype") != "/Image" or set(replacement) != {"/Decode"}:
            raise WriterError(RejectionCode.INVALID_PLAN, "unsupported stream dictionary revision")
        return generic.StreamObject(
            dict_data=_raw_dictionary(entries, replacement, preserve_encoding=True),
            encoded_data=original._data,
        )
    try:
        decoded = snapshot.decoder.decode_stream(revision.ref)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    if revision.decoded_sha256 != hashlib.sha256(decoded).hexdigest():
        raise WriterError(RejectionCode.SOURCE_CHANGED, "object stream hash differs")
    planned = revision.decoded if revision.decoded is not None else decoded
    return _replacement_stream(entries, planned, replacement)


def _content_edits(
    snapshot: _SourceSnapshot,
    revisions: Sequence[ContentRevision],
    stream_entries: dict[ObjectRef, tuple[tuple[str, bytes], ...]],
) -> list[_Edit]:
    """Patch content streams, taking any resource revision of an edited stream along."""
    edits = []
    for revision in revisions:
        entries, decoded = _read_content(snapshot, revision.stream)
        updated = apply_content_patches(
            decoded,
            revision.stream,
            revision.decoded_sha256,
            revision.patches,
            policy=snapshot.policy,
        )
        if revision.stream in stream_entries:
            entries = _merged_entries(entries, stream_entries.pop(revision.stream))
            edits.append((revision.stream, entries, updated))
        elif updated != decoded:
            edits.append((revision.stream, entries, updated))
    return edits


def _content_resource_entries(
    snapshot: _SourceSnapshot, object_revisions: Sequence[ObjectRevision]
) -> dict[ObjectRef, tuple[tuple[str, bytes], ...]]:
    """Return the /Resources revisions of Form and appearance content streams."""
    entries: dict[ObjectRef, tuple[tuple[str, bytes], ...]] = {}
    for item in object_revisions:
        if item.ref not in snapshot.content_streams:
            continue
        if (
            {name for name, _ in item.entries} != {"/Resources"}
            or len(item.entries) != 1
            or item.decoded is not None
            or item.decoded_sha256 is not None
            or item.ref in snapshot.pages
        ):
            raise WriterError(
                RejectionCode.INVALID_PLAN, "content stream revision is not resources"
            )
        entries[item.ref] = item.entries
    return entries


def _merged_entries(entries: _RawEntries, changes: tuple[tuple[str, bytes], ...]) -> _RawEntries:
    replaced = dict(changes)
    if not set(replaced) <= {_name_text(key) for key, _ in entries}:
        raise WriterError(RejectionCode.INVALID_PLAN, "content stream revision adds an entry")
    return tuple((key, replaced.get(_name_text(key), value)) for key, value in entries)


def _resource_revised_stream(
    snapshot: _SourceSnapshot, ref: ObjectRef, changes: tuple[tuple[str, bytes], ...]
) -> generic.StreamObject:
    """Replace a content stream's resources and keep its encoded data byte for byte."""
    original = snapshot.decoder.reader.get_object(
        IndirectObject(ref.number, ref.generation, snapshot.decoder.reader)
    )
    if not isinstance(original, StreamObject):
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a stream")
    entries = _merged_entries(_object_entries(snapshot, ref), changes)
    return generic.StreamObject(
        dict_data=_raw_dictionary(entries, preserve_encoding=True),
        encoded_data=original._data,
    )


def _has_string(raw: bytes) -> bool:
    """Report whether a raw value contains a literal or hexadecimal string."""
    cursor = 0
    while cursor < len(raw):
        if raw.startswith((b"<<", b">>"), cursor):
            cursor += 2
        elif raw[cursor] in b"(<":
            return True
        elif raw[cursor] == ord("/") or raw[cursor] == ord("%"):
            cursor = _after_ignored_token(raw, cursor) or cursor + 1
        else:
            cursor += 1
    return False


def _stream_object_strings(
    snapshot: _SourceSnapshot, ref: ObjectRef, values: Mapping[str, bytes]
) -> dict[str, generic.PdfObject]:
    """Parse the string-holding values of an encrypted object stream member.

    Object stream members store strings unencrypted, so their bytes copied into a top-level
    object would decrypt into garbage; pyHanko encrypts the parsed strings when it writes them.
    """
    if not snapshot.inventory.encrypted or ref.number not in snapshot.decoder.reader.xref_objStm:
        return {}
    # Trailer values are never encrypted, so strings parse as plain text with live references.
    # pyHanko leaves this constructor untyped.
    container = generic.TrailerReference(snapshot.reader)  # type: ignore[no-untyped-call]
    return {
        name: generic.read_object(BytesIO(raw), container)
        for name, raw in values.items()
        if _has_string(raw)
    }


_HEX_STRING: Final[re.Pattern[bytes]] = re.compile(rb"<([0-9A-Fa-f\x00\t\n\x0c\r ]*)>\Z")


def _revision_value(raw: bytes, *, encrypted: bool) -> generic.PdfObject:
    """Write a planned value as raw bytes; pyHanko encrypts a new string of an encrypted file."""
    match = _HEX_STRING.fullmatch(raw)
    if not encrypted or (match is None and not raw.startswith(b"(")):
        return _RawValue(raw)
    if match is None:
        raise WriterError(RejectionCode.INVALID_PLAN, "planned string is not hexadecimal")
    return generic.ByteStringObject(bytes.fromhex(match.group(1).decode("ascii")))


def _revised_object(snapshot: _SourceSnapshot, revision: ObjectRevision) -> generic.PdfObject:
    """Build a qualified shading or function object from its untouched raw entries."""
    if revision.ref not in snapshot.reachable:
        raise WriterError(RejectionCode.INVALID_PLAN, "object revision is not reachable")
    if revision.ref in snapshot.pages or revision.ref in snapshot.content_streams:
        raise WriterError(RejectionCode.INVALID_PLAN, "object revision targets content or a page")
    if len(dict(revision.entries)) != len(revision.entries):
        raise WriterError(RejectionCode.INVALID_PLAN, "object revision repeats an entry")
    entries = _object_entries(snapshot, revision.ref)
    encrypted = snapshot.inventory.encrypted
    raw_values = {_name_text(key): value for key, value in entries} | dict(revision.entries)
    replacement = {
        **{name: _revision_value(value, encrypted=encrypted) for name, value in revision.entries},
        **_stream_object_strings(snapshot, revision.ref, raw_values),
    }
    original = snapshot.decoder.reader.get_object(
        IndirectObject(revision.ref.number, revision.ref.generation, snapshot.decoder.reader)
    )
    if isinstance(original, StreamObject):
        return _revised_stream(snapshot, revision, original, entries, replacement)
    if revision.decoded is not None or revision.decoded_sha256 is not None:
        raise WriterError(RejectionCode.INVALID_PLAN, "dictionary revision has stream data")
    return _raw_dictionary(entries, replacement)


def _write_revision(
    snapshot: _SourceSnapshot,
    edits: Sequence[_Edit],
    added: Sequence[tuple[ObjectRef, generic.PdfObject]] = (),
    replaced: Sequence[tuple[ObjectRef, generic.PdfObject]] = (),
) -> bytes:
    writer = _PreservationWriter(snapshot.stream, snapshot.reader, snapshot.next_number)
    for ref, entries, updated in edits:
        writer.objects[(ref.generation, ref.number)] = _replacement_stream(entries, updated)
    for ref, value in replaced:
        writer.objects[(ref.generation, ref.number)] = value
    for ref, value in added:
        reference = writer.add_object(value)
        if (reference.idnum, reference.generation) != (ref.number, ref.generation):
            raise WriterError(RejectionCode.INVALID_PLAN, "new object number differs")
    output_stream = _BoundedRevisionOutput(snapshot.policy.max_output_bytes)
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    return output_stream.getvalue()


def append_content_patch_revision(
    source: bytes,
    ref: ObjectRef,
    expected_sha256: str,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> bytes:
    """Apply one page-content patch set under the default policy, keeping bytes on no-op."""
    revision = ContentRevision(ref, expected_decoded_sha256, tuple(patches))
    return append_content_batch_revision(source, expected_sha256, (revision,))


def append_content_batch_revision(  # noqa: PLR0913 - plan parts are keyword-only
    source: bytes,
    expected_sha256: str,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy | None = None,
    isolation: ResourceIsolation | None = None,
    canvases: Sequence[PageCanvas] = (),
    object_revisions: Sequence[ObjectRevision] = (),
) -> bytes:
    """Replace changed content streams and add planned clones and canvases in one revision."""
    return _append_content_batch_revision(
        source,
        expected_sha256,
        revisions,
        policy=policy or InspectionPolicy(),
        isolation=isolation,
        canvases=canvases,
        object_revisions=object_revisions,
    )


def _append_content_batch_revision(  # noqa: PLR0913 - plan parts are keyword-only
    source: bytes,
    expected_sha256: str,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy,
    isolation: ResourceIsolation | None,
    canvases: Sequence[PageCanvas],
    object_revisions: Sequence[ObjectRevision],
    source_inventory: DocumentInventory | None = None,
) -> bytes:
    """Write a revision, optionally reusing inspection of these exact source bytes and policy."""
    isolation = isolation or ResourceIsolation()
    with parser_errors_as(_malformed):
        if not revisions and isolation.empty and not canvases and not object_revisions:
            raise WriterError(
                RejectionCode.INVALID_PLAN, "content revision requires at least one stream"
            )
        refs = [revision.stream for revision in revisions]
        if len(set(refs)) != len(refs):
            raise WriterError(RejectionCode.INVALID_PLAN, "content revision repeats a stream")
        if any(not revision.patches for revision in revisions):
            raise WriterError(
                RejectionCode.INVALID_PLAN, "content revision requires at least one patch"
            )
        snapshot = _open_source(source, expected_sha256, policy, source_inventory=source_inventory)
        object_refs = [item.ref for item in object_revisions]
        if len(object_refs) != len(set(object_refs)):
            raise WriterError(RejectionCode.INVALID_PLAN, "object revisions overlap")
        stream_entries = _content_resource_entries(snapshot, object_revisions)
        edits = _content_edits(snapshot, revisions, stream_entries)
        added, replaced = _new_objects(snapshot, isolation, canvases, object_revisions)
        remaining = [item for item in object_revisions if item.ref not in snapshot.content_streams]
        if {item.ref for item in remaining} & {ref for ref, _ in replaced}:
            raise WriterError(RejectionCode.INVALID_PLAN, "object revisions overlap")
        replaced.extend(
            (ref, _resource_revised_stream(snapshot, ref, entries))
            for ref, entries in stream_entries.items()
        )
        replaced.extend((item.ref, _revised_object(snapshot, item)) for item in remaining)
        if not edits and not added and not replaced:
            return source
        _check_page_output(snapshot, edits)
        return _write_revision(snapshot, edits, added, replaced)


def append_comment_revision(
    source: bytes,
    ref: ObjectRef,
    expected_sha256: str,
    *,
    policy: InspectionPolicy | None = None,
) -> bytes:
    """Append a diagnostic content comment in a new PDF revision."""
    with parser_errors_as(_malformed):
        snapshot = _open_source(source, expected_sha256, policy or InspectionPolicy())
        entries, decoded = _read_content(snapshot, ref)
        insertion = ContentPatch(
            source=SourceSpan(
                stream=ref,
                offset=len(decoded),
                length=0,
                role="diagnostic_comment",
                sha256=hashlib.sha256(b"").hexdigest(),
            ),
            replacement=DIAGNOSTIC_COMMENT,
        )
        updated = apply_content_patches(
            decoded, ref, hashlib.sha256(decoded).hexdigest(), (insertion,), policy=snapshot.policy
        )
        edits = ((ref, entries, updated),)
        _check_page_output(snapshot, edits)
        return _write_revision(snapshot, edits)
