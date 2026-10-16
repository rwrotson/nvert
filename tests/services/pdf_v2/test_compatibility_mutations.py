import hashlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from pyhanko.pdf_utils import generic

from nvert.services.pdf_v2 import writer
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.types import DIAGNOSTIC_COMMENT, InspectionPolicy, ObjectRef
from nvert.services.pdf_v2.verify import verify_comment_candidate

# Each test forges a candidate that relies on a newly accepted input form and checks that the
# independent verifier still rejects the revision.


def _forged_revision(
    source: bytes,
    ref: ObjectRef,
    *,
    next_number: int | None = None,
    generation: int | None = None,
    plain_stream: bool = False,
) -> bytes:
    """Write a comment revision through the writer internals with one forged detail."""
    snapshot = writer._open_source(source, hashlib.sha256(source).hexdigest(), InspectionPolicy())
    original, decoded = writer._read_content(snapshot, ref)
    updated = decoded + b"\n" + DIAGNOSTIC_COMMENT
    forged = writer._PreservationWriter(
        snapshot.stream, snapshot.reader, next_number or snapshot.next_number
    )
    stream = writer._replacement_stream(original, updated)
    if plain_stream:
        # An Identity crypt filter stores the stream unencrypted inside an encrypted document.
        stream = generic.StreamObject(stream_data=updated)
        stream.add_crypt_filter(
            name=generic.NameObject("/Identity"), handler=forged.security_handler
        )
    target = ref.generation if generation is None else generation
    forged.objects[(target, ref.number)] = stream
    output = BytesIO()
    forged.write(output)  # type: ignore[no-untyped-call]
    return output.getvalue()


def test_new_revision_cannot_reuse_quartz_xref_stream_number(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    source = xref_stream_pdf(size=5, list_self=False)
    ref = ObjectRef(4, 0)
    # The old allocation started at /Size, giving the new xref stream the source's number.
    candidate = _forged_revision(source, ref, next_number=5)

    with pytest.raises(VerificationError):
        verify_comment_candidate(source, candidate, ref)


def test_encrypted_document_rejects_unencrypted_replacement_stream() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    page.obj.Contents = pdf.make_stream(b"1 0 0 rg 0 0 20 20 re f\n")
    stream = BytesIO()
    pdf.save(stream, encryption=pikepdf.Encryption(owner="owner", user="", R=6, aes=True))
    source = stream.getvalue()
    ref = inspect_bytes(source).page_contents[0].streams[0]
    candidate = _forged_revision(source, ref, plain_stream=True)
    assert DIAGNOSTIC_COMMENT.strip() in candidate[len(source) :]

    with pytest.raises(VerificationError) as caught:
        verify_comment_candidate(source, candidate, ref)
    assert caught.value.check == "edited_stream"


def test_trailing_bytes_are_not_tolerated_inside_the_new_revision(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg\n").read_bytes() + b"Access denied."
    ref = inspect_bytes(source).page_contents[0].streams[0]
    candidate = writer.append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    verify_comment_candidate(source, candidate, ref)
    # Repeating the inert tail after the revision's first object leaves unreferenced bytes.
    end = candidate.index(b"endobj", len(source)) + len(b"endobj")
    padded = candidate[:end] + b"\nAccess denied." + candidate[end:]

    with pytest.raises(VerificationError):
        verify_comment_candidate(source, padded, ref)


def test_new_revision_cannot_add_an_orphaned_generation(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    source = xref_stream_pdf(xref_generation=1)
    ref = ObjectRef(4, 0)
    # The source's xref stream may declare generation 1; an edited ordinary object may not.
    candidate = _forged_revision(source, ref, generation=1)

    with pytest.raises(VerificationError):
        verify_comment_candidate(source, candidate, ref)
