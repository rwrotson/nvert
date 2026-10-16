import hashlib
import re
from collections.abc import Buffer, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import BinaryIO

from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.pdf_utils.xref import TrailerDictionary

from nvert.services.pdf_v2.crypt import authenticate
from nvert.services.pdf_v2.decode import IndependentContentDecoder, check_decoded_page_output
from nvert.services.pdf_v2.errors import (
    InspectionError,
    RejectionCode,
    WriterError,
    parser_errors_as,
)
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.layout import (
    OBJECT_HEADER,
    PDF_DELIMITERS,
    body_end,
    final_startxref,
)
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.readers import latest_trailer, strict_pyhanko_reader
from nvert.services.pdf_v2.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)

type _Edit = tuple[ObjectRef, generic.StreamObject, bytes]
# Entries the writer sets for each new revision, plus pyHanko's xref stream entries.
_REVISION_TRAILER_KEYS = frozenset({"/Prev", "/Size", "/ID"}) | TrailerDictionary.non_trailer_keys


class _BoundedRevisionOutput(BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit

    def write(self, data: Buffer) -> int:
        if self.tell() + memoryview(data).nbytes > self._limit:
            raise WriterError(RejectionCode.RESOURCE_LIMIT, "revision output exceeds byte limit")
        return super().write(data)


_NEGATIVE_ZERO = re.compile(rb"-(?:0+(?:\.0*)?|\.0+)")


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


def _has_negative_zero_in_dictionary(data: bytes) -> bool:
    depth = 0
    cursor = 0
    while cursor < len(data):
        ignored_end = _after_ignored_token(data, cursor)
        if ignored_end is not None:
            cursor = ignored_end
        elif data.startswith(b"<<", cursor):
            depth += 1
            cursor += 2
        elif data.startswith(b">>", cursor):
            depth -= 1
            cursor += 2
            if depth == 0:
                return False
        elif data[cursor] in PDF_DELIMITERS:
            cursor += 1
        else:
            end = _after_pdf_word(data, cursor)
            if depth and _NEGATIVE_ZERO.fullmatch(data[cursor:end]):
                return True
            cursor = end
    return False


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

    def _update_meta(self) -> None:
        pass

    def _populate_trailer(self, trailer: generic.DictionaryObject) -> None:
        super()._populate_trailer(trailer)  # type: ignore[no-untyped-call]
        # pyHanko and pypdf inherit keys from earlier trailers, but qpdf reads only the last one.
        # Repeating only the last trailer's keys keeps every reader's view unchanged.
        for key in trailer.keys() - latest_trailer(self.prev).keys() - _REVISION_TRAILER_KEYS:
            del trailer[key]

    def _write_header(self, stream: BinaryIO) -> None:
        super()._write_header(stream)  # type: ignore[no-untyped-call]
        # An object header must follow a delimiter; the source may end in trailing bytes.
        if not self.input_stream.getvalue().endswith((b"\n", b"\r")):
            stream.write(b"\n")


def _validate_source_layout(source: bytes, declared_size: int, policy: InspectionPolicy) -> int:
    """Return the first object number free for a new revision."""
    end = body_end(source, policy.max_trailing_bytes)
    xref_offset = None if end is None else final_startxref(source, end)
    if xref_offset is None:
        raise WriterError(RejectionCode.MALFORMED_INPUT, "final startxref is missing")
    if source.startswith(b"xref", xref_offset):
        return declared_size
    header = OBJECT_HEADER.match(source, xref_offset)
    if header is None or int(header.group(1)) > declared_size:
        raise WriterError(RejectionCode.MALFORMED_INPUT, "xref stream exceeds trailer size")
    # Quartz append mode numbers its xref stream /Size; skip it so the new one cannot reuse it.
    return max(declared_size, int(header.group(1)) + 1)


def _malformed(message: str) -> WriterError:
    return WriterError(RejectionCode.MALFORMED_INPUT, message)


@dataclass(frozen=True, slots=True)
class _SourceSnapshot:
    data: bytes
    stream: BytesIO
    reader: PdfFileReader
    next_number: int
    decoder: IndependentContentDecoder
    inventory: DocumentInventory
    page_streams: frozenset[ObjectRef]
    policy: InspectionPolicy


def _open_source(source: bytes, expected_sha256: str, policy: InspectionPolicy) -> _SourceSnapshot:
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
    if reader.embedded_signatures:
        raise WriterError(RejectionCode.SIGNED_INPUT, "signed input is inspect-only")
    next_number = _validate_source_layout(source, int(reader.trailer["/Size"]), policy)
    try:
        inventory = inspect_bytes(source, policy)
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
        page_streams=frozenset(
            ref for contents in inventory.page_contents for ref in contents.streams
        ),
        policy=policy,
    )


def _read_content(snapshot: _SourceSnapshot, ref: ObjectRef) -> tuple[generic.StreamObject, bytes]:
    if ref not in snapshot.page_streams:
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a page content stream")
    # pyHanko leaves these PDF object and writer methods untyped.
    obj_ref = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, snapshot.reader
    )
    original = obj_ref.get_object()  # type: ignore[no-untyped-call]
    if not isinstance(original, generic.StreamObject):
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a stream")
    xref_offset = snapshot.decoder.reader.xref[ref.generation][ref.number]
    if _has_negative_zero_in_dictionary(snapshot.data[xref_offset:]):
        raise WriterError(
            RejectionCode.UNSUPPORTED_SERIALIZATION,
            "unsupported negative-zero serialization in stream dictionary",
        )
    try:
        decoded = snapshot.decoder.decode_stream(ref)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    return original, decoded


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


def _replacement_stream(original: generic.StreamObject, updated: bytes) -> generic.StreamObject:
    replacement_dict = generic.DictionaryObject(  # type: ignore[no-untyped-call]
        {
            key: original.raw_get(key)
            for key in original
            if key not in ("/Length", "/Filter", "/DecodeParms")
        }
    )
    replacement = generic.StreamObject(dict_data=replacement_dict, stream_data=updated)
    replacement.compress()  # type: ignore[no-untyped-call]
    return replacement


def _write_revision(snapshot: _SourceSnapshot, edits: Sequence[_Edit]) -> bytes:
    writer = _PreservationWriter(snapshot.stream, snapshot.reader, snapshot.next_number)
    for ref, original, updated in edits:
        writer.objects[(ref.generation, ref.number)] = _replacement_stream(original, updated)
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


def append_content_batch_revision(
    source: bytes,
    expected_sha256: str,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy | None = None,
) -> bytes:
    """Replace changed page-content streams in one revision, or keep source bytes."""
    with parser_errors_as(_malformed):
        if not revisions:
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
        snapshot = _open_source(source, expected_sha256, policy or InspectionPolicy())
        edits = []
        for revision in revisions:
            original, decoded = _read_content(snapshot, revision.stream)
            updated = apply_content_patches(
                decoded,
                revision.stream,
                revision.decoded_sha256,
                revision.patches,
                policy=snapshot.policy,
            )
            if updated != decoded:
                edits.append((revision.stream, original, updated))
        if not edits:
            return source
        _check_page_output(snapshot, edits)
        return _write_revision(snapshot, edits)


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
        original, decoded = _read_content(snapshot, ref)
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
        edits = ((ref, original, updated),)
        _check_page_output(snapshot, edits)
        return _write_revision(snapshot, edits)
