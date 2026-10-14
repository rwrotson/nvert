import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO

import pikepdf
from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError
from pypdf.generic import DictionaryObject, IndirectObject, PdfObject, StreamObject, read_object

from nvert.services.pdf_v2.decode import check_page_content_output, decode_stream_bytes
from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import (
    MAX_QUALIFIED_CONTENT_BYTES,
    ContentPatch,
    ContentRevision,
    ObjectRef,
    VerificationReport,
)

_DOCUMENT_ID_PARTS = 2
_PDF_WHITESPACE = b"\x00\t\n\x0c\r "
_CLASSIC_XREF_TABLE = re.compile(
    rb"xref\n(?:[0-9]+ [1-9][0-9]*\n(?:[0-9]{10} [0-9]{5} [nf] \n)+)+\Z"
)


class VerificationError(Exception):
    """Report an unauthorized change in a probe revision."""


@dataclass(frozen=True, slots=True)
class _DecoderSnapshot:
    source: bytes
    reader: PdfReader


def _protected_stream_dictionary(obj: pikepdf.Object) -> bytes:
    protected = pikepdf.Dictionary(
        {
            str(key): obj.stream_dict[str(key)]
            for key in obj.stream_dict
            if key not in ("/Length", "/Filter", "/DecodeParms")
        }
    )
    return protected.unparse()


def _check_edited_stream(
    original: pikepdf.Object,
    updated: pikepdf.Object,
    expected_content: bytes,
    snapshot: _DecoderSnapshot,
    ref: ObjectRef,
) -> None:
    if not isinstance(original, pikepdf.Stream) or not isinstance(updated, pikepdf.Stream):
        raise VerificationError("edited object is not a stream")
    if _protected_stream_dictionary(original) != _protected_stream_dictionary(updated):
        raise VerificationError("edited stream dictionary changed")
    try:
        independently_decoded = decode_stream_bytes(snapshot.source, ref, _reader=snapshot.reader)
    except InspectionError as error:
        raise VerificationError(f"{error.code}: {error}") from error
    if independently_decoded != expected_content:
        raise VerificationError("edited stream has unexpected content")
    try:
        qpdf_decoded = updated.read_bytes()
    except pikepdf.PdfError as error:
        raise VerificationError("cannot decode edited stream with qpdf") from error
    if qpdf_decoded != independently_decoded:
        raise VerificationError("edited stream decoders disagree")


def _check_untouched_object(
    original: pikepdf.Object, updated: pikepdf.Object, ref: ObjectRef
) -> None:
    if isinstance(original, pikepdf.Stream):
        if not isinstance(updated, pikepdf.Stream):
            raise VerificationError(f"stream type changed: {ref}")
        if original.stream_dict.unparse() != updated.stream_dict.unparse():
            raise VerificationError(f"stream dictionary changed: {ref}")
        if original.read_raw_bytes() != updated.read_raw_bytes():
            raise VerificationError(f"stream bytes changed: {ref}")
    elif original.unparse() != updated.unparse():
        raise VerificationError(f"object changed: {ref}")


def _check_existing_objects(
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    snapshot: _DecoderSnapshot,
    expected_content: dict[ObjectRef, bytes],
) -> None:
    source_xref = original.get_xref_table()
    for item in original.objects:
        if item is None or not isinstance(item, pikepdf.Object):
            continue
        ref = ObjectRef(*item.objgen)
        if item.objgen not in source_xref:
            continue
        try:
            updated = candidate.get_object(item.objgen)
        except (KeyError, RuntimeError) as error:
            raise VerificationError(f"original object disappeared: {ref}") from error
        if ref in expected_content:
            _check_edited_stream(item, updated, expected_content[ref], snapshot, ref)
        else:
            _check_untouched_object(item, updated, ref)


def _live_refs(reader: PdfReader) -> set[ObjectRef]:
    refs = {
        ObjectRef(number, generation)
        for generation, entries in reader.xref.items()
        for number in entries
        if number != 0
    }
    refs.update(ObjectRef(number, 0) for number in reader.xref_objStm)
    return refs


def _xref_binding(reader: PdfReader, ref: ObjectRef) -> tuple[str, int, int]:
    if ref.generation == 0 and ref.number in reader.xref_objStm:
        stream, index = reader.xref_objStm[ref.number]
        return "compressed", stream, index
    offset = reader.xref.get(ref.generation, {}).get(ref.number)
    if offset is None:
        raise VerificationError(f"original object disappeared: {ref}")
    return "direct", offset, 0


def _serialized_object(value: PdfObject | None) -> bytes:
    if value is None:
        raise VerificationError("unresolved indirect object")
    output = BytesIO()
    value.write_to_stream(output)
    return output.getvalue()


def _last_startxref(candidate: bytes) -> int:
    pointer = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", candidate)
    if pointer is None:
        raise VerificationError("last startxref is missing")
    return int(pointer.group(1))


def _latest_xref_stream_ref(candidate: bytes) -> ObjectRef | None:
    offset = _last_startxref(candidate)
    if candidate.startswith(b"xref", offset):
        return None
    header = re.match(rb"(\d+)\s+(\d+)\s+obj\b", candidate[offset:])
    if header is None:
        raise VerificationError("last startxref does not identify an xref stream")
    return ObjectRef(int(header.group(1)), int(header.group(2)))


def _check_revision_link(
    source: bytes, candidate: bytes, reader: PdfReader, updated: pikepdf.Pdf
) -> None:
    latest = _latest_xref_stream_ref(candidate)
    if latest is None:
        previous = reader.trailer.get("/Prev")
    else:
        previous = updated.get_object((latest.number, latest.generation)).get("/Prev")
    if previous is None or int(previous) != _last_startxref(source):
        raise VerificationError("revision chain does not point to the source")


def _trailer_value(value: object) -> bytes:
    if isinstance(value, pikepdf.Object):
        return value.unparse()
    return str(value).encode("ascii")


def _protected_trailer(pdf: pikepdf.Pdf, has_xref_stream: bool) -> dict[str, bytes]:
    bookkeeping = {"/Prev", "/Size", "/ID", "/XRefStm"}
    if has_xref_stream:
        bookkeeping.update({"/Type", "/W", "/Index", "/Length", "/Filter", "/DecodeParms"})
    return {
        str(key): _trailer_value(pdf.trailer[str(key)])
        for key in pdf.trailer
        if str(key) not in bookkeeping
    }


def _check_trailer(
    source: bytes, candidate: bytes, original: pikepdf.Pdf, updated: pikepdf.Pdf
) -> None:
    before = _protected_trailer(original, _latest_xref_stream_ref(source) is not None)
    after = _protected_trailer(updated, _latest_xref_stream_ref(candidate) is not None)
    if before != after:
        raise VerificationError("protected trailer entry changed")
    original_id = original.trailer.get("/ID")
    updated_id = updated.trailer.get("/ID")
    if updated_id is not None and (
        not isinstance(updated_id, pikepdf.Array) or len(updated_id) != _DOCUMENT_ID_PARTS
    ):
        raise VerificationError("invalid trailer ID")
    if original_id is not None and (
        updated_id is None
        or not isinstance(original_id, pikepdf.Array)
        or len(original_id) != _DOCUMENT_ID_PARTS
        or _trailer_value(original_id[0]) != _trailer_value(updated_id[0])
    ):
        raise VerificationError("first trailer ID changed")
    expected_size = max(
        int(original.trailer["/Size"]),
        (_latest_xref_stream_ref(candidate) or ObjectRef(0, 0)).number + 1,
    )
    if int(updated.trailer["/Size"]) != expected_size:
        raise VerificationError("trailer size changed")


def _check_unexpected_revisions(
    original: PdfReader, candidate: PdfReader, refs: set[ObjectRef]
) -> None:
    for ref in refs:
        old = original.get_object(IndirectObject(ref.number, ref.generation, original))
        new = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if type(old) is not type(new) or _serialized_object(old) != _serialized_object(new):
            raise VerificationError(f"object changed: {ref}")


def _check_xref_objects(
    original: PdfReader,
    candidate: PdfReader,
    edited: set[ObjectRef],
    source_bytes: bytes,
    candidate_bytes: bytes,
) -> None:
    prior = _live_refs(original)
    current = _live_refs(candidate)
    for ref in prior - current:
        raise VerificationError(f"original object disappeared: {ref}")
    added = current - prior
    bookkeeping = _latest_xref_stream_ref(candidate_bytes)
    allowed = {bookkeeping} if bookkeeping is not None else set()
    if added != allowed:
        raise VerificationError(f"unexpected new object: {added ^ allowed}")
    for ref in added:
        item = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if not isinstance(item, StreamObject) or item.get("/Type") != "/XRef":
            raise VerificationError(f"unexpected new object: {ref}")
    revised = {
        ObjectRef(number, generation)
        for generation, entries in candidate.xref.items()
        for number, offset in entries.items()
        if number != 0 and offset >= len(source_bytes)
    }
    unexpected = revised - edited - allowed
    _check_unexpected_revisions(original, candidate, unexpected & prior)
    if revised != edited | allowed:
        raise VerificationError(f"unexpected revised object: {revised ^ (edited | allowed)}")
    for ref in prior - edited:
        # Exact source prefix and unchanged xref binding preserve the original object bytes.
        if _xref_binding(original, ref) != _xref_binding(candidate, ref):
            raise VerificationError(f"object changed: {ref}")


def _check_new_xref_frees(candidate: bytes) -> None:
    try:
        reader = PdfFileReader(BytesIO(candidate), strict=True)
        freed = reader.xrefs.refs_freed_in_revision(reader.total_revisions - 1)
    except (ValueError, KeyError, TypeError, PyHankoReadError) as error:
        raise VerificationError("cannot inspect candidate xref") from error
    if freed:
        raise VerificationError("unexpected free xref entry")


def _check_object_zero_xref(candidate: bytes, reader: PdfReader) -> None:
    latest = _latest_xref_stream_ref(candidate)
    if latest is None:
        xref = candidate[_last_startxref(candidate) :]
        if re.match(rb"xref\n0 [1-9][0-9]*\n0000000000 65535 f \n", xref) is None:
            raise VerificationError("object-zero xref entry changed")
        return
    stream = reader.get_object(IndirectObject(latest.number, latest.generation, reader))
    if not isinstance(stream, StreamObject):
        raise VerificationError("object-zero xref entry changed")
    widths = stream.get("/W")
    index = stream.get("/Index")
    if (
        widths is None
        or index is None
        or [int(value) for value in widths] != [1, 8, 2]
        or [int(value) for value in index[:2]] != [0, 1]
        or stream.get_data()[:11] != b"\x00" * 9 + b"\xff\xff"
    ):
        raise VerificationError("object-zero xref entry changed")


def _appended_object_end(candidate: bytes, reader: PdfReader, ref: ObjectRef, offset: int) -> int:
    stream = BytesIO(candidate)
    stream.seek(offset)
    try:
        number, generation = reader.read_object_header(stream)
        if (number, generation) != (ref.number, ref.generation):
            raise VerificationError(f"xref points to the wrong object: {ref}")
        read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError(f"cannot parse appended object: {ref}") from error
    cursor = stream.tell()
    while cursor < len(candidate) and candidate[cursor] in _PDF_WHITESPACE:
        cursor += 1
    if candidate[cursor : cursor + len(b"endobj")] != b"endobj":
        raise VerificationError(f"appended object has no terminator: {ref}")
    return cursor + len(b"endobj")


def _check_appended_object_layout(source: bytes, candidate: bytes, reader: PdfReader) -> None:
    objects = sorted(
        (
            (offset, ObjectRef(number, generation))
            for generation, entries in reader.xref.items()
            for number, offset in entries.items()
            if number != 0 and offset >= len(source)
        ),
        key=lambda item: item[0],
    )
    cursor = len(source)
    for offset, ref in objects:
        if offset < cursor or candidate[cursor:offset].strip(_PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes")
        cursor = _appended_object_end(candidate, reader, ref, offset)
    xref_offset = _last_startxref(candidate)
    if _latest_xref_stream_ref(candidate) is None:
        if xref_offset < cursor or candidate[cursor:xref_offset].strip(_PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes")
    elif re.fullmatch(rb"[\x00\t\n\x0c\r ]*startxref\s+\d+\s+%%EOF\s*", candidate[cursor:]) is None:
        raise VerificationError("unreferenced appended bytes")


def _check_classic_trailer_tail(candidate: bytes, reader: PdfReader) -> None:
    if _latest_xref_stream_ref(candidate) is not None:
        return
    marker = candidate.find(b"trailer\n", _last_startxref(candidate))
    if _CLASSIC_XREF_TABLE.fullmatch(candidate[_last_startxref(candidate) : marker]) is None:
        raise VerificationError("unexpected classic trailer bytes")
    stream = BytesIO(candidate)
    stream.seek(marker + len(b"trailer\n"))
    try:
        trailer = read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot parse classic trailer") from error
    if (
        not isinstance(trailer, DictionaryObject)
        or re.fullmatch(
            rb"[\x00\t\n\x0c\r ]*startxref\s+\d+\s+%%EOF\s*", candidate[stream.tell() :]
        )
        is None
    ):
        raise VerificationError("unexpected classic trailer bytes")


def _verify_candidate(
    source: bytes, candidate: bytes, expected_content: dict[ObjectRef, bytes]
) -> VerificationReport:
    if not expected_content:
        if candidate != source:
            raise VerificationError("no-op candidate differs from source")
        digest = hashlib.sha256(source).hexdigest()
        return VerificationReport(
            input_sha256=digest,
            output_sha256=digest,
            changed_objects=(),
            original_prefix=True,
        )
    if not candidate.startswith(source):
        raise VerificationError("original bytes are not an exact prefix")
    try:
        original_reader = PdfReader(BytesIO(source), strict=True)
        candidate_reader = PdfReader(BytesIO(candidate), strict=True)
        original_page_count = len(original_reader.pages)
        candidate_page_count = len(candidate_reader.pages)
    except (ValueError, KeyError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot read revision page tree") from error
    if original_page_count != candidate_page_count:
        raise VerificationError("page count changed")
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as updated:
        _check_existing_objects(
            original, updated, _DecoderSnapshot(candidate, candidate_reader), expected_content
        )
        _check_xref_objects(
            original_reader, candidate_reader, set(expected_content), source, candidate
        )
        _check_new_xref_frees(candidate)
        _check_object_zero_xref(candidate, candidate_reader)
        _check_trailer(source, candidate, original, updated)
        _check_revision_link(source, candidate, candidate_reader, updated)
        _check_appended_object_layout(source, candidate, candidate_reader)
        _check_classic_trailer_tail(candidate, candidate_reader)
    return VerificationReport(
        input_sha256=hashlib.sha256(source).hexdigest(),
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        changed_objects=tuple(
            sorted(expected_content, key=lambda ref: (ref.number, ref.generation))
        ),
        original_prefix=True,
    )


def _original_content(source: bytes, edited: ObjectRef) -> bytes:
    try:
        return decode_stream_bytes(source, edited)
    except InspectionError as error:
        raise VerificationError(f"{error.code}: {error}") from error


def _finish_expected_content(chunks: list[bytes], tail: bytes, output_size: int) -> bytes:
    if output_size > MAX_QUALIFIED_CONTENT_BYTES:
        raise VerificationError("RESOURCE_LIMIT: decoded content output exceeds byte limit")
    chunks.append(tail)
    return b"".join(chunks)


def _expected_patched_content(
    original: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> bytes:
    if hashlib.sha256(original).hexdigest() != expected_decoded_sha256:
        raise VerificationError("decoded stream hash changed")
    if not patches:
        raise VerificationError("content revision requires at least one patch")
    cursor = 0
    last_offset: int | None = None
    output_size = len(original)
    chunks: list[bytes] = []
    for patch in sorted(patches, key=lambda item: item.source.offset):
        span = patch.source
        end = span.offset + span.length
        if span.stream != edited:
            raise VerificationError("patch belongs to a different stream")
        if span.offset < 0 or span.length < 0 or end > len(original):
            raise VerificationError("patch span is outside the decoded stream")
        if span.offset < cursor or span.offset == last_offset:
            raise VerificationError("patch spans overlap")
        if hashlib.sha256(original[span.offset : end]).hexdigest() != span.sha256:
            raise VerificationError("patch source bytes changed")
        output_size += len(patch.replacement) - span.length
        chunks.extend((original[cursor : span.offset], patch.replacement))
        cursor = end
        last_offset = span.offset
    return _finish_expected_content(chunks, original[cursor:], output_size)


def verify_content_patch_candidate(
    source: bytes,
    candidate: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> VerificationReport:
    """Check one stream patch revision or byte-identical no-op."""
    revision = ContentRevision(edited, expected_decoded_sha256, tuple(patches))
    return verify_content_batch_candidate(source, candidate, (revision,))


def verify_content_batch_candidate(
    source: bytes, candidate: bytes, revisions: Sequence[ContentRevision]
) -> VerificationReport:
    """Check changed streams, untouched objects, and byte-identical no-ops."""
    if not revisions:
        raise VerificationError("content revision requires at least one stream")
    expected: dict[ObjectRef, bytes] = {}
    seen: set[ObjectRef] = set()
    for revision in revisions:
        ref = revision.stream
        if ref in seen:
            raise VerificationError("content revision repeats a stream")
        seen.add(ref)
        original = _original_content(source, ref)
        patched = _expected_patched_content(
            original, ref, revision.decoded_sha256, revision.patches
        )
        if patched != original:
            expected[ref] = patched
    report = _verify_candidate(source, candidate, expected)
    if expected:
        try:
            check_page_content_output(candidate, set(expected))
        except InspectionError as error:
            raise VerificationError(f"{error.code}: {error}") from error
    return report


def verify_comment_candidate(
    source: bytes, candidate: bytes, edited: ObjectRef
) -> VerificationReport:
    """Check that a candidate only adds a comment and revision bookkeeping."""
    expected = _original_content(source, edited) + b"\n% nvert preservation probe\n"
    report = _verify_candidate(source, candidate, {edited: expected})
    try:
        check_page_content_output(candidate, {edited})
    except InspectionError as error:
        raise VerificationError(f"{error.code}: {error}") from error
    return report
