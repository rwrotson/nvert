import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO

import pikepdf
from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError
from pypdf.generic import DictionaryObject, IndirectObject, PdfObject, StreamObject, read_object

from nvert.services.pdf_v2.decode import (
    check_page_content_output,
    decode_stream_bytes,
    decode_with_reader,
)
from nvert.services.pdf_v2.errors import (
    InspectionError,
    RejectionCode,
    VerificationError,
    parser_errors_as,
)
from nvert.services.pdf_v2.layout import (
    OBJECT_HEADER,
    PDF_WHITESPACE,
    STARTXREF_TAIL,
    body_end,
    final_startxref,
)
from nvert.services.pdf_v2.readers import strict_pyhanko_reader, strict_pypdf_reader
from nvert.services.pdf_v2.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    VerificationReport,
)

_DOCUMENT_ID_PARTS = 2
# pikepdf reports unmapped qpdf C++ exceptions, such as std::bad_cast, as RuntimeError.
_QPDF_ERRORS: tuple[type[Exception], ...] = (RuntimeError,)
_OBJECT_ZERO_ENTRY = re.compile(rb"xref\n0 [1-9][0-9]*\n0000000000 65535 f \n")
_CLASSIC_XREF_TABLE = re.compile(
    rb"xref\n(?:[0-9]+ [1-9][0-9]*\n(?:[0-9]{10} [0-9]{5} [nf] \n)+)+\Z"
)


@dataclass(frozen=True, slots=True)
class _DecoderSnapshot:
    reader: PdfReader
    policy: InspectionPolicy


# Printable ASCII except PDF delimiters and the "#" escape character.
_NAME_REGULAR = frozenset(range(0x21, 0x7F)) - frozenset(b"()<>[]{}/%#")


def _name_token(key: str) -> bytes:
    """Serialize a dictionary key as PDF name syntax, escaping bytes that are not regular."""
    # pikepdf decodes name bytes as UTF-8 with surrogateescape; reverse it to recover the bytes.
    raw = key.encode("utf-8", "surrogateescape")
    return b"/" + b"".join(
        bytes((byte,)) if byte in _NAME_REGULAR else b"#%02x" % byte for byte in raw[1:]
    )


def _protected_stream_dictionary(obj: pikepdf.Object) -> bytes:
    # Rebuilding a pikepdf.Dictionary from non-UTF-8 keys fails in qpdf, so serialize directly.
    dictionary = obj.stream_dict
    entries = (
        _name_token(key) + b" " + _unparsed_value(dictionary[key])
        for key in sorted(dictionary.keys())
        if key not in ("/Length", "/Filter", "/DecodeParms")
    )
    return b"<< " + b" ".join(entries) + b" >>"


def _check_edited_stream(
    original: object,
    updated: object,
    expected_content: bytes,
    snapshot: _DecoderSnapshot,
    ref: ObjectRef,
) -> None:
    if not isinstance(original, pikepdf.Stream) or not isinstance(updated, pikepdf.Stream):
        raise VerificationError("edited object is not a stream", check="edited_stream")
    if _protected_stream_dictionary(original) != _protected_stream_dictionary(updated):
        raise VerificationError("edited stream dictionary changed", check="edited_stream")
    try:
        independently_decoded = decode_with_reader(snapshot.reader, ref, snapshot.policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="edited_stream", code=error.code) from error
    if independently_decoded != expected_content:
        raise VerificationError("edited stream has unexpected content", check="edited_stream")
    try:
        qpdf_decoded = updated.read_bytes()
    except pikepdf.PdfError as error:
        raise VerificationError(
            "cannot decode edited stream with qpdf", check="edited_stream"
        ) from error
    if qpdf_decoded != independently_decoded:
        raise VerificationError("edited stream decoders disagree", check="edited_stream")


def _scalar_identity(value: object) -> tuple[str, str]:
    # pikepdf returns indirect numbers, booleans, and nulls as Python values; str keeps "0.10".
    return type(value).__name__, str(value)


type _ObjGen = tuple[int, int]


def _canonical(value: object, known: frozenset[_ObjGen], ancestors: tuple[_ObjGen, ...]) -> bytes:
    """Serialize a nested value, keeping xref references and inlining qpdf's temporary objects."""
    if isinstance(value, pikepdf.Object) and value.is_indirect:
        objgen: _ObjGen = value.objgen
        if objgen in known:
            return b"%d %d R" % objgen
        # qpdf numbers objects it creates in memory, such as pushed-down inherited page
        # attributes, after the file's last object, so their numbers differ between revisions.
        if objgen in ancestors:
            return b"<cycle>"
        ancestors = (*ancestors, objgen)
    return _canonical_body(value, known, ancestors)


def _canonical_body(
    value: object, known: frozenset[_ObjGen], ancestors: tuple[_ObjGen, ...]
) -> bytes:
    if not isinstance(value, pikepdf.Object):
        return repr(_scalar_identity(value)).encode()
    if isinstance(value, pikepdf.Stream):
        digest = hashlib.sha256(value.read_raw_bytes()).hexdigest().encode()
        return b"stream " + _canonical_body(value.stream_dict, known, ancestors) + b" " + digest
    if isinstance(value, pikepdf.Dictionary):
        entries = (
            _name_token(key) + b" " + _canonical(value[key], known, ancestors)
            for key in sorted(value.keys())
        )
        return b"<< " + b" ".join(entries) + b" >>"
    if isinstance(value, pikepdf.Array):
        return b"[ " + b" ".join(_canonical(item, known, ancestors) for item in value) + b" ]"
    return value.unparse()


@dataclass(frozen=True, slots=True)
class _KnownObjects:
    original: frozenset[_ObjGen]
    updated: frozenset[_ObjGen]


def _same_value(original: object, updated: object, known: _KnownObjects) -> bool:
    if isinstance(original, pikepdf.Object) and isinstance(updated, pikepdf.Object):
        # The compared objects themselves are expanded; only their children stay references.
        return _canonical_body(original, known.original, ()) == _canonical_body(
            updated, known.updated, ()
        )
    if isinstance(original, pikepdf.Object) or isinstance(updated, pikepdf.Object):
        return False
    return _scalar_identity(original) == _scalar_identity(updated)


def _check_untouched_object(
    original: object, updated: object, ref: ObjectRef, known: _KnownObjects
) -> None:
    if isinstance(original, pikepdf.Stream):
        if not isinstance(updated, pikepdf.Stream):
            raise VerificationError(f"stream type changed: {ref}", check="existing_objects")
        if not _same_value(original.stream_dict, updated.stream_dict, known):
            raise VerificationError(f"stream dictionary changed: {ref}", check="existing_objects")
        if original.read_raw_bytes() != updated.read_raw_bytes():
            raise VerificationError(f"stream bytes changed: {ref}", check="existing_objects")
    elif not _same_value(original, updated, known):
        raise VerificationError(f"object changed: {ref}", check="existing_objects")


def _check_existing_objects(
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    snapshot: _DecoderSnapshot,
    expected_content: dict[ObjectRef, bytes],
) -> None:
    # qpdf lists only in-use entries, so every key names an object to compare.
    known = _KnownObjects(
        frozenset(original.get_xref_table()), frozenset(candidate.get_xref_table())
    )
    for objgen in known.original:
        ref = ObjectRef(*objgen)
        item = original.get_object(objgen)
        try:
            updated = candidate.get_object(objgen)
        except (KeyError, RuntimeError) as error:
            raise VerificationError(
                f"original object disappeared: {ref}", check="existing_objects"
            ) from error
        if ref in expected_content:
            _check_edited_stream(item, updated, expected_content[ref], snapshot, ref)
        else:
            _check_untouched_object(item, updated, ref, known)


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
        raise VerificationError(f"original object disappeared: {ref}", check="xref_objects")
    return "direct", offset, 0


def _serialized_object(value: PdfObject | None) -> bytes:
    if value is None:
        raise VerificationError("unresolved indirect object", check="xref_objects")
    output = BytesIO()
    value.write_to_stream(output)
    return output.getvalue()


@dataclass(frozen=True, slots=True)
class _RevisionLayout:
    startxref: int
    xref_stream: ObjectRef | None


def _revision_layout(data: bytes, end: int | None = None) -> _RevisionLayout:
    # Only the final startxref can be followed by nothing but its offset and %%EOF.
    end = len(data) if end is None else end
    offset = final_startxref(data, end)
    if offset is None:
        raise VerificationError("last startxref is missing", check="revision_layout")
    if data.startswith(b"xref", offset):
        return _RevisionLayout(offset, None)
    header = OBJECT_HEADER.match(data, offset)
    if header is None:
        raise VerificationError(
            "last startxref does not identify an xref stream", check="revision_layout"
        )
    return _RevisionLayout(offset, ObjectRef(int(header.group(1)), int(header.group(2))))


def _check_revision_link(
    source: _RevisionLayout, candidate: _RevisionLayout, reader: PdfReader, updated: pikepdf.Pdf
) -> None:
    latest = candidate.xref_stream
    if latest is None:
        previous = reader.trailer.get("/Prev")
    else:
        previous = updated.get_object((latest.number, latest.generation)).get("/Prev")
    if previous is None or int(previous) != source.startxref:
        raise VerificationError(
            "revision chain does not point to the source", check="revision_bookkeeping"
        )


def _unparsed_value(value: object) -> bytes:
    if isinstance(value, pikepdf.Object):
        return value.unparse()
    return str(value).encode("ascii")


def _protected_trailer(pdf: pikepdf.Pdf, has_xref_stream: bool) -> dict[str, bytes]:
    bookkeeping = {"/Prev", "/Size", "/ID", "/XRefStm"}
    if has_xref_stream:
        bookkeeping.update({"/Type", "/W", "/Index", "/Length", "/Filter", "/DecodeParms"})
    return {
        str(key): _unparsed_value(pdf.trailer[str(key)])
        for key in pdf.trailer
        if str(key) not in bookkeeping
    }


def _check_trailer(
    source: _RevisionLayout,
    candidate: _RevisionLayout,
    original: pikepdf.Pdf,
    updated: pikepdf.Pdf,
) -> None:
    before = _protected_trailer(original, source.xref_stream is not None)
    after = _protected_trailer(updated, candidate.xref_stream is not None)
    if before != after:
        raise VerificationError("protected trailer entry changed", check="revision_bookkeeping")
    original_id = original.trailer.get("/ID")
    updated_id = updated.trailer.get("/ID")
    if updated_id is not None and (
        not isinstance(updated_id, pikepdf.Array) or len(updated_id) != _DOCUMENT_ID_PARTS
    ):
        raise VerificationError("invalid trailer ID", check="revision_bookkeeping")
    if original_id is not None and (
        updated_id is None
        or not isinstance(original_id, pikepdf.Array)
        or len(original_id) != _DOCUMENT_ID_PARTS
        or _unparsed_value(original_id[0]) != _unparsed_value(updated_id[0])
    ):
        raise VerificationError("first trailer ID changed", check="revision_bookkeeping")
    expected_size = max(
        int(original.trailer["/Size"]),
        (candidate.xref_stream or ObjectRef(0, 0)).number + 1,
    )
    if int(updated.trailer["/Size"]) != expected_size:
        raise VerificationError("trailer size changed", check="revision_bookkeeping")


def _check_unexpected_revisions(
    original: PdfReader, candidate: PdfReader, refs: set[ObjectRef]
) -> None:
    for ref in refs:
        old = original.get_object(IndirectObject(ref.number, ref.generation, original))
        new = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if type(old) is not type(new) or _serialized_object(old) != _serialized_object(new):
            raise VerificationError(f"object changed: {ref}", check="xref_objects")


def _check_xref_objects(
    original: PdfReader,
    candidate: PdfReader,
    edited: set[ObjectRef],
    source_size: int,
    layout: _RevisionLayout,
) -> None:
    prior = _live_refs(original)
    current = _live_refs(candidate)
    for ref in prior - current:
        raise VerificationError(f"original object disappeared: {ref}", check="xref_objects")
    added = current - prior
    bookkeeping = layout.xref_stream
    allowed = {bookkeeping} if bookkeeping is not None else set()
    if added != allowed:
        raise VerificationError(f"unexpected new object: {added ^ allowed}", check="xref_objects")
    for ref in added:
        item = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if not isinstance(item, StreamObject) or item.get("/Type") != "/XRef":
            raise VerificationError(f"unexpected new object: {ref}", check="xref_objects")
    revised = {
        ObjectRef(number, generation)
        for generation, entries in candidate.xref.items()
        for number, offset in entries.items()
        if number != 0 and offset >= source_size
    }
    unexpected = revised - edited - allowed
    _check_unexpected_revisions(original, candidate, unexpected & prior)
    if revised != edited | allowed:
        raise VerificationError(
            f"unexpected revised object: {revised ^ (edited | allowed)}", check="xref_objects"
        )
    for ref in prior - edited:
        # Exact source prefix and unchanged xref binding preserve the original object bytes.
        if _xref_binding(original, ref) != _xref_binding(candidate, ref):
            raise VerificationError(f"object changed: {ref}", check="xref_objects")


def _check_new_xref_frees(candidate: bytes, password: str) -> None:
    try:
        reader, _ = strict_pyhanko_reader(BytesIO(candidate), password)
        freed = reader.xrefs.refs_freed_in_revision(reader.total_revisions - 1)
    except (ValueError, KeyError, TypeError, PyHankoReadError) as error:
        raise VerificationError(
            "cannot inspect candidate xref", check="revision_bookkeeping"
        ) from error
    if freed:
        raise VerificationError("unexpected free xref entry", check="revision_bookkeeping")


def _check_object_zero_xref(candidate: bytes, layout: _RevisionLayout, reader: PdfReader) -> None:
    latest = layout.xref_stream
    if latest is None:
        if _OBJECT_ZERO_ENTRY.match(candidate, layout.startxref) is None:
            raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")
        return
    stream = reader.get_object(IndirectObject(latest.number, latest.generation, reader))
    if not isinstance(stream, StreamObject):
        raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")
    widths = stream.get("/W")
    index = stream.get("/Index")
    if (
        widths is None
        or index is None
        or [int(value) for value in widths] != [1, 8, 2]
        or [int(value) for value in index[:2]] != [0, 1]
        or stream.get_data()[:11] != b"\x00" * 9 + b"\xff\xff"
    ):
        raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")


def _appended_object_end(candidate: bytes, reader: PdfReader, ref: ObjectRef, offset: int) -> int:
    stream = BytesIO(candidate)
    stream.seek(offset)
    try:
        number, generation = reader.read_object_header(stream)
        if (number, generation) != (ref.number, ref.generation):
            raise VerificationError(
                f"xref points to the wrong object: {ref}", check="revision_layout"
            )
        read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError(
            f"cannot parse appended object: {ref}", check="revision_layout"
        ) from error
    cursor = stream.tell()
    while cursor < len(candidate) and candidate[cursor] in PDF_WHITESPACE:
        cursor += 1
    if candidate[cursor : cursor + len(b"endobj")] != b"endobj":
        raise VerificationError(
            f"appended object has no terminator: {ref}", check="revision_layout"
        )
    return cursor + len(b"endobj")


def _check_appended_object_layout(
    source_size: int, candidate: bytes, layout: _RevisionLayout, reader: PdfReader
) -> None:
    objects = sorted(
        (
            (offset, ObjectRef(number, generation))
            for generation, entries in reader.xref.items()
            for number, offset in entries.items()
            if number != 0 and offset >= source_size
        ),
        key=lambda item: item[0],
    )
    cursor = source_size
    for offset, ref in objects:
        if offset < cursor or candidate[cursor:offset].strip(PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes", check="revision_layout")
        cursor = _appended_object_end(candidate, reader, ref, offset)
    xref_offset = layout.startxref
    if layout.xref_stream is None:
        if xref_offset < cursor or candidate[cursor:xref_offset].strip(PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes", check="revision_layout")
    elif STARTXREF_TAIL.fullmatch(candidate, cursor) is None:
        raise VerificationError("unreferenced appended bytes", check="revision_layout")


def _check_classic_trailer_tail(
    candidate: bytes, layout: _RevisionLayout, reader: PdfReader
) -> None:
    if layout.xref_stream is not None:
        return
    marker = candidate.find(b"trailer\n", layout.startxref)
    if _CLASSIC_XREF_TABLE.fullmatch(candidate, layout.startxref, max(marker, 0)) is None:
        raise VerificationError("unexpected classic trailer bytes", check="revision_layout")
    stream = BytesIO(candidate)
    stream.seek(marker + len(b"trailer\n"))
    try:
        trailer = read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot parse classic trailer", check="revision_layout") from error
    if (
        not isinstance(trailer, DictionaryObject)
        or STARTXREF_TAIL.fullmatch(candidate, stream.tell()) is None
    ):
        raise VerificationError("unexpected classic trailer bytes", check="revision_layout")


def _verify_candidate(
    source: bytes,
    candidate: bytes,
    expected_content: dict[ObjectRef, bytes],
    policy: InspectionPolicy,
) -> VerificationReport:
    if not expected_content:
        if candidate != source:
            raise VerificationError("no-op candidate differs from source", check="document")
        digest = hashlib.sha256(source).hexdigest()
        return VerificationReport(
            input_sha256=digest,
            output_sha256=digest,
            changed_objects=(),
            original_prefix=True,
        )
    if not candidate.startswith(source):
        raise VerificationError("original bytes are not an exact prefix", check="document")
    try:
        original_reader = strict_pypdf_reader(source, policy.password)
        candidate_reader = strict_pypdf_reader(candidate, policy.password)
        original_page_count = len(original_reader.pages)
        candidate_page_count = len(candidate_reader.pages)
    except (ValueError, KeyError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot read revision page tree", check="document") from error
    if original_page_count != candidate_page_count:
        raise VerificationError("page count changed", check="document")
    source_end = body_end(source, policy.max_trailing_bytes)
    if source_end is None:
        raise VerificationError("unsafe bytes after the final %%EOF", check="revision_layout")
    source_layout = _revision_layout(source, source_end)
    candidate_layout = _revision_layout(candidate)
    with (
        pikepdf.open(BytesIO(source), password=policy.password) as original,
        pikepdf.open(BytesIO(candidate), password=policy.password) as updated,
    ):
        _check_existing_objects(
            original, updated, _DecoderSnapshot(candidate_reader, policy), expected_content
        )
        _check_xref_objects(
            original_reader,
            candidate_reader,
            set(expected_content),
            len(source),
            candidate_layout,
        )
        _check_new_xref_frees(candidate, policy.password)
        _check_object_zero_xref(candidate, candidate_layout, candidate_reader)
        _check_trailer(source_layout, candidate_layout, original, updated)
        _check_revision_link(source_layout, candidate_layout, candidate_reader, updated)
        _check_appended_object_layout(len(source), candidate, candidate_layout, candidate_reader)
        _check_classic_trailer_tail(candidate, candidate_layout, candidate_reader)
    return VerificationReport(
        input_sha256=hashlib.sha256(source).hexdigest(),
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        changed_objects=tuple(
            sorted(expected_content, key=lambda ref: (ref.number, ref.generation))
        ),
        original_prefix=True,
    )


def _original_content(source: bytes, edited: ObjectRef, policy: InspectionPolicy) -> bytes:
    try:
        return decode_stream_bytes(source, edited, policy=policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="plan", code=error.code) from error


def _finish_expected_content(
    chunks: list[bytes], tail: bytes, output_size: int, limit: int
) -> bytes:
    if output_size > limit:
        raise VerificationError(
            "decoded content output exceeds byte limit",
            check="content_limit",
            code=RejectionCode.RESOURCE_LIMIT,
        )
    chunks.append(tail)
    return b"".join(chunks)


# Deliberately independent of patches.apply_content_patches so a writer defect cannot
# certify itself.
def _expected_patched_content(
    original: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
    limit: int,
) -> bytes:
    if hashlib.sha256(original).hexdigest() != expected_decoded_sha256:
        raise VerificationError("decoded stream hash changed", check="plan")
    if not patches:
        raise VerificationError("content revision requires at least one patch", check="plan")
    cursor = 0
    last_offset: int | None = None
    output_size = len(original)
    chunks: list[bytes] = []
    for patch in sorted(patches, key=lambda item: item.source.offset):
        span = patch.source
        end = span.offset + span.length
        if span.stream != edited:
            raise VerificationError("patch belongs to a different stream", check="plan")
        if span.offset < 0 or span.length < 0 or end > len(original):
            raise VerificationError("patch span is outside the decoded stream", check="plan")
        if span.offset < cursor or span.offset == last_offset:
            raise VerificationError("patch spans overlap", check="plan")
        if hashlib.sha256(original[span.offset : end]).hexdigest() != span.sha256:
            raise VerificationError("patch source bytes changed", check="plan")
        output_size += len(patch.replacement) - span.length
        chunks.extend((original[cursor : span.offset], patch.replacement))
        cursor = end
        last_offset = span.offset
    return _finish_expected_content(chunks, original[cursor:], output_size, limit)


def _unreadable_candidate(message: str) -> VerificationError:
    return VerificationError(message, check="document")


def verify_content_patch_candidate(
    source: bytes,
    candidate: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> VerificationReport:
    """Check one stream patch revision or byte-identical no-op under the default policy."""
    revision = ContentRevision(edited, expected_decoded_sha256, tuple(patches))
    return verify_content_batch_candidate(source, candidate, (revision,))


def verify_content_batch_candidate(
    source: bytes,
    candidate: bytes,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy | None = None,
) -> VerificationReport:
    """Check changed streams, untouched objects, and byte-identical no-ops."""
    policy = policy or InspectionPolicy()
    if not revisions:
        raise VerificationError("content revision requires at least one stream", check="plan")
    expected: dict[ObjectRef, bytes] = {}
    seen: set[ObjectRef] = set()
    for revision in revisions:
        ref = revision.stream
        if ref in seen:
            raise VerificationError("content revision repeats a stream", check="plan")
        seen.add(ref)
        original = _original_content(source, ref, policy)
        patched = _expected_patched_content(
            original, ref, revision.decoded_sha256, revision.patches, policy.max_page_content_bytes
        )
        if patched != original:
            expected[ref] = patched
    with parser_errors_as(_unreadable_candidate, _QPDF_ERRORS):
        report = _verify_candidate(source, candidate, expected, policy)
    if expected:
        try:
            check_page_content_output(candidate, set(expected), policy=policy)
        except InspectionError as error:
            raise VerificationError(str(error), check="content_limit", code=error.code) from error
    return report


def verify_comment_candidate(
    source: bytes,
    candidate: bytes,
    edited: ObjectRef,
    *,
    policy: InspectionPolicy | None = None,
) -> VerificationReport:
    """Check that a candidate only adds a comment and revision bookkeeping."""
    policy = policy or InspectionPolicy()
    expected = _original_content(source, edited, policy) + DIAGNOSTIC_COMMENT
    with parser_errors_as(_unreadable_candidate, _QPDF_ERRORS):
        report = _verify_candidate(source, candidate, {edited: expected}, policy)
    try:
        check_page_content_output(candidate, {edited}, policy=policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="content_limit", code=error.code) from error
    return report
