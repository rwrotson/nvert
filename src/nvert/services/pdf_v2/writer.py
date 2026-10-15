import hashlib
import re
from collections.abc import Buffer, Sequence
from io import BytesIO

from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf.generic import ArrayObject, IndirectObject

from nvert.services.pdf_v2.decode import check_page_content_output, decode_stream_bytes
from nvert.services.pdf_v2.errors import (
    InspectionError,
    RejectionCode,
    WriterError,
    parser_errors_as,
)
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.readers import strict_pypdf_reader
from nvert.services.pdf_v2.types import (
    ContentPatch,
    ContentRevision,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)


class _BoundedRevisionOutput(BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit

    def write(self, data: Buffer) -> int:
        if self.tell() + memoryview(data).nbytes > self._limit:
            raise WriterError(RejectionCode.RESOURCE_LIMIT, "revision output exceeds byte limit")
        return super().write(data)


_NEGATIVE_ZERO = re.compile(rb"-(?:0+(?:\.0*)?|\.0+)")
_PDF_DELIMITERS = b"\x00\t\n\x0c\r ()<>[]{}/%"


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
        while cursor < len(data) and data[cursor] not in _PDF_DELIMITERS:
            cursor += 1
        return cursor
    return None


def _after_pdf_word(data: bytes, cursor: int) -> int:
    cursor += 1
    while cursor < len(data) and data[cursor] not in _PDF_DELIMITERS:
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
        elif data[cursor] in _PDF_DELIMITERS:
            cursor += 1
        else:
            end = _after_pdf_word(data, cursor)
            if depth and _NEGATIVE_ZERO.fullmatch(data[cursor:end]):
                return True
            cursor = end
    return False


class _PreservationWriter(IncrementalPdfFileWriter):
    output_version = (1, 0)

    def __init__(self, stream: BytesIO, reader: PdfFileReader) -> None:
        super().__init__(stream, prev=reader)
        # pyHanko expects the last allocated ID, while /Size is the next free ID.
        self._lastobj_id = int(reader.trailer["/Size"]) - 1

    def _update_meta(self) -> None:
        pass


def _is_page_content(source: bytes, ref: ObjectRef) -> bool:
    reader = strict_pypdf_reader(source)
    for page in reader.pages:
        contents = page.raw_get("/Contents") if "/Contents" in page else None
        if isinstance(contents, IndirectObject):
            if (contents.idnum, contents.generation) == (ref.number, ref.generation):
                return True
            contents = contents.get_object()
        if isinstance(contents, ArrayObject):
            for item in contents:
                if isinstance(item, IndirectObject) and (
                    item.idnum,
                    item.generation,
                ) == (ref.number, ref.generation):
                    return True
    return False


def _validate_source_layout(source: bytes, declared_size: int) -> None:
    tail = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*\Z", source)
    if tail is None:
        raise WriterError(RejectionCode.MALFORMED_INPUT, "final startxref is missing")
    xref_offset = int(tail.group(1))
    if not source.startswith(b"xref", xref_offset):
        header = re.match(rb"(\d+)\s+\d+\s+obj\b", source[xref_offset:])
        if header is None or int(header.group(1)) >= declared_size:
            raise WriterError(RejectionCode.MALFORMED_INPUT, "xref stream exceeds trailer size")


def _malformed(message: str) -> WriterError:
    return WriterError(RejectionCode.MALFORMED_INPUT, message)


def _open_source(source: bytes, expected_sha256: str) -> tuple[BytesIO, PdfFileReader]:
    if hashlib.sha256(source).hexdigest() != expected_sha256:
        raise WriterError(RejectionCode.SOURCE_CHANGED, "source hash changed")
    input_stream = BytesIO(source)
    reader = PdfFileReader(input_stream, strict=True)
    if reader.encrypt_dict:
        raise WriterError(
            RejectionCode.UNSUPPORTED_ENCRYPTION, "encrypted input requires a qualified writer path"
        )
    if reader.embedded_signatures:
        raise WriterError(RejectionCode.SIGNED_INPUT, "signed input is inspect-only")
    _validate_source_layout(source, int(reader.trailer["/Size"]))
    return input_stream, reader


def _read_content(
    source: bytes, reader: PdfFileReader, ref: ObjectRef, policy: InspectionPolicy
) -> tuple[generic.StreamObject, bytes]:
    if not _is_page_content(source, ref):
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a page content stream")
    # pyHanko leaves these PDF object and writer methods untyped.
    obj_ref = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, reader
    )
    original = obj_ref.get_object()  # type: ignore[no-untyped-call]
    if not isinstance(original, generic.StreamObject):
        raise WriterError(RejectionCode.INVALID_PLAN, "target is not a stream")
    xref_offset = strict_pypdf_reader(source).xref[ref.generation][ref.number]
    if _has_negative_zero_in_dictionary(source[xref_offset:]):
        raise WriterError(
            RejectionCode.UNSUPPORTED_SERIALIZATION,
            "unsupported negative-zero serialization in stream dictionary",
        )
    try:
        decoded = decode_stream_bytes(source, ref, policy=policy)
    except InspectionError as error:
        raise WriterError(error.code, str(error)) from error
    return original, decoded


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


def _write_revision(
    input_stream: BytesIO,
    reader: PdfFileReader,
    edits: Sequence[tuple[ObjectRef, generic.StreamObject, bytes]],
    policy: InspectionPolicy,
) -> bytes:
    writer = _PreservationWriter(input_stream, reader)
    for ref, original, updated in edits:
        writer.objects[(ref.generation, ref.number)] = _replacement_stream(original, updated)
    output_stream = _BoundedRevisionOutput(policy.max_output_bytes)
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
    policy = policy or InspectionPolicy()
    with parser_errors_as(_malformed):
        if not revisions:
            raise WriterError(
                RejectionCode.INVALID_PLAN, "content revision requires at least one stream"
            )
        refs = [revision.stream for revision in revisions]
        if len(set(refs)) != len(refs):
            raise WriterError(RejectionCode.INVALID_PLAN, "content revision repeats a stream")
        input_stream, reader = _open_source(source, expected_sha256)
        edits = []
        for revision in revisions:
            if not revision.patches:
                raise WriterError(
                    RejectionCode.INVALID_PLAN, "content revision requires at least one patch"
                )
            original, decoded = _read_content(source, reader, revision.stream, policy)
            updated = apply_content_patches(
                decoded,
                revision.stream,
                revision.decoded_sha256,
                revision.patches,
                policy=policy,
            )
            if updated != decoded:
                edits.append((revision.stream, original, updated))
        if not edits:
            return source
        try:
            check_page_content_output(
                source,
                {ref for ref, _, _ in edits},
                {ref: updated for ref, _, updated in edits},
                policy=policy,
            )
        except InspectionError as error:
            raise WriterError(error.code, str(error)) from error
        return _write_revision(input_stream, reader, edits, policy)


def append_comment_revision(
    source: bytes,
    ref: ObjectRef,
    expected_sha256: str,
    *,
    policy: InspectionPolicy | None = None,
) -> bytes:
    """Append a diagnostic content comment in a new PDF revision."""
    policy = policy or InspectionPolicy()
    with parser_errors_as(_malformed):
        input_stream, reader = _open_source(source, expected_sha256)
        original, decoded = _read_content(source, reader, ref, policy)
        insertion = ContentPatch(
            source=SourceSpan(
                stream=ref,
                offset=len(decoded),
                length=0,
                role="diagnostic_comment",
                sha256=hashlib.sha256(b"").hexdigest(),
            ),
            replacement=b"\n% nvert preservation probe\n",
        )
        updated = apply_content_patches(
            decoded, ref, hashlib.sha256(decoded).hexdigest(), (insertion,), policy=policy
        )
        try:
            check_page_content_output(source, {ref}, {ref: updated}, policy=policy)
        except InspectionError as error:
            raise WriterError(error.code, str(error)) from error
        return _write_revision(input_stream, reader, ((ref, original, updated),), policy)
