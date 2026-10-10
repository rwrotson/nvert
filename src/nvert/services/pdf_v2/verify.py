import hashlib
from io import BytesIO

import pikepdf
from pypdf import PdfReader

from nvert.services.pdf_v2.types import ObjectRef, VerificationReport


class VerificationError(Exception):
    """Report an unauthorized change in a probe revision."""


def _protected_stream_dictionary(obj: pikepdf.Object) -> bytes:
    protected = pikepdf.Dictionary(
        {
            str(key): obj.stream_dict[str(key)]
            for key in obj.stream_dict
            if key not in ("/Length", "/Filter", "/DecodeParms")
        }
    )
    return protected.unparse()


def _check_edited_stream(original: pikepdf.Object, updated: pikepdf.Object) -> None:
    if not isinstance(original, pikepdf.Stream) or not isinstance(updated, pikepdf.Stream):
        raise VerificationError("edited object is not a stream")
    if _protected_stream_dictionary(original) != _protected_stream_dictionary(updated):
        raise VerificationError("edited stream dictionary changed")
    if updated.read_bytes() != original.read_bytes() + b"\n% nvert preservation probe\n":
        raise VerificationError("edited stream has unexpected content")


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
    elif original.unparse(resolved=True) != updated.unparse(resolved=True):
        raise VerificationError(f"object changed: {ref}")


def _check_existing_objects(
    original: pikepdf.Pdf, candidate: pikepdf.Pdf, edited: ObjectRef
) -> None:
    for item in original.objects:
        if item is None:
            continue
        ref = ObjectRef(*item.objgen)
        try:
            updated = candidate.get_object(item.objgen)
        except (KeyError, RuntimeError) as error:
            raise VerificationError(f"original object disappeared: {ref}") from error
        if ref == edited:
            _check_edited_stream(item, updated)
        else:
            _check_untouched_object(item, updated, ref)


def _check_added_objects(original: pikepdf.Pdf, candidate: pikepdf.Pdf) -> None:
    prior = {item.objgen for item in original.objects if item is not None}
    for item in candidate.objects:
        if item is None or item.objgen in prior:
            continue
        if not isinstance(item, pikepdf.Stream) or item.stream_dict.get("/Type") != "/XRef":
            raise VerificationError(f"unexpected new object: {item.objgen}")


def verify_comment_candidate(
    source: bytes, candidate: bytes, edited: ObjectRef
) -> VerificationReport:
    """Check that a candidate only adds a comment and revision bookkeeping."""
    if not candidate.startswith(source):
        raise VerificationError("original bytes are not an exact prefix")
    original_reader = PdfReader(BytesIO(source), strict=True)
    candidate_reader = PdfReader(BytesIO(candidate), strict=True)
    if len(original_reader.pages) != len(candidate_reader.pages):
        raise VerificationError("page count changed")
    with pikepdf.open(BytesIO(source)) as original, pikepdf.open(BytesIO(candidate)) as updated:
        _check_existing_objects(original, updated, edited)
        _check_added_objects(original, updated)
    return VerificationReport(
        input_sha256=hashlib.sha256(source).hexdigest(),
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        changed_objects=(edited,),
        original_prefix=True,
    )
