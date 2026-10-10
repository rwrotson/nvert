import hashlib
from collections.abc import Sequence
from io import BytesIO

from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError
from pypdf.generic import ArrayObject, IndirectObject

from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.types import ContentPatch, ObjectRef, SourceSpan


class WriterError(Exception):
    """Describe a rejected preservation writer request."""


class _PreservationWriter(IncrementalPdfFileWriter):
    output_version = (1, 0)

    def __init__(self, stream: BytesIO, reader: PdfFileReader) -> None:
        super().__init__(stream, prev=reader)
        # pyHanko expects the last allocated ID, while /Size is the next free ID.
        self._lastobj_id = int(reader.trailer["/Size"]) - 1

    def _update_meta(self) -> None:
        pass


def _is_page_content(source: bytes, ref: ObjectRef) -> bool:
    reader = PdfReader(BytesIO(source), strict=True)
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


def _check_reader_policy(reader: PdfFileReader, source: bytes, ref: ObjectRef) -> None:
    if reader.encrypt_dict:
        raise WriterError("encrypted input requires a qualified writer path")
    try:
        signed = bool(reader.embedded_signatures)
        is_page_content = _is_page_content(source, ref)
    except (ValueError, KeyError, TypeError, PyHankoReadError, PyPdfReadError) as error:
        raise WriterError(f"malformed input: {error}") from error
    if signed:
        raise WriterError("signed input is inspect-only")
    if not is_page_content:
        raise WriterError("target is not a page content stream")


def _read_content(
    source: bytes, ref: ObjectRef, expected_sha256: str
) -> tuple[BytesIO, PdfFileReader, generic.StreamObject, bytes]:
    if hashlib.sha256(source).hexdigest() != expected_sha256:
        raise WriterError("source hash changed")
    input_stream = BytesIO(source)
    try:
        reader = PdfFileReader(input_stream, strict=True)
    except (ValueError, KeyError, TypeError, PyHankoReadError) as error:
        raise WriterError(f"malformed input: {error}") from error
    _check_reader_policy(reader, source, ref)
    # pyHanko leaves these PDF object and writer methods untyped.
    obj_ref = generic.IndirectObject(  # type: ignore[no-untyped-call]
        ref.number, ref.generation, reader
    )
    original = obj_ref.get_object()  # type: ignore[no-untyped-call]
    if not isinstance(original, generic.StreamObject):
        raise WriterError("target is not a stream")
    if "/DecodeParms" in original:
        raise WriterError("filtered stream parameters are not qualified")
    # qpdf accepts an empty encoded stream with /FlateDecode; pyHanko's decoder does not.
    decoded = b"" if not original.encoded_data else original.data
    return input_stream, reader, original, decoded


def _write_revision(
    input_stream: BytesIO,
    reader: PdfFileReader,
    original: generic.StreamObject,
    ref: ObjectRef,
    updated: bytes,
) -> bytes:
    replacement_dict = generic.DictionaryObject(  # type: ignore[no-untyped-call]
        {
            key: original.raw_get(key)
            for key in original
            if key not in ("/Length", "/Filter", "/DecodeParms")
        }
    )
    replacement = generic.StreamObject(dict_data=replacement_dict, stream_data=updated)
    replacement.compress()  # type: ignore[no-untyped-call]
    writer = _PreservationWriter(input_stream, reader)
    writer.objects[(ref.generation, ref.number)] = replacement
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]
    return output_stream.getvalue()


def append_content_patch_revision(
    source: bytes,
    ref: ObjectRef,
    expected_sha256: str,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> bytes:
    """Append one verified page-content stream revision."""
    input_stream, reader, original, decoded = _read_content(source, ref, expected_sha256)
    if not patches:
        raise WriterError("content revision requires at least one patch")
    updated = apply_content_patches(decoded, ref, expected_decoded_sha256, patches)
    return _write_revision(input_stream, reader, original, ref, updated)


def append_comment_revision(source: bytes, ref: ObjectRef, expected_sha256: str) -> bytes:
    """Append a diagnostic content comment in a new PDF revision."""
    input_stream, reader, original, decoded = _read_content(source, ref, expected_sha256)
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
    updated = apply_content_patches(decoded, ref, hashlib.sha256(decoded).hexdigest(), (insertion,))
    return _write_revision(input_stream, reader, original, ref, updated)
