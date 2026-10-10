import hashlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader

from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.verify import VerificationError, verify_comment_candidate
from nvert.services.pdf_v2.writer import WriterError, _PreservationWriter, append_comment_revision


def _content_ref(source: bytes) -> ObjectRef:
    with pikepdf.open(BytesIO(source)) as pdf:
        return ObjectRef(*pdf.pages[0].Contents.objgen)


def test_comment_revision_preserves_prefix_and_page(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"% original\n0 0 m 10 10 l S\n").read_bytes()
    ref = _content_ref(source)

    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    report = verify_comment_candidate(source, candidate, ref)
    assert report.changed_objects == (ref,)
    assert report.original_prefix
    assert candidate.startswith(source)
    original_reader = PdfReader(BytesIO(source), strict=True)
    candidate_reader = PdfReader(BytesIO(candidate), strict=True)
    assert candidate_reader.pdf_header == original_reader.pdf_header
    assert len(candidate_reader.pages) == len(original_reader.pages)
    assert candidate_reader.pages[0].mediabox == original_reader.pages[0].mediabox
    assert candidate_reader.metadata == original_reader.metadata
    assert candidate_reader.trailer["/Size"] == original_reader.trailer["/Size"]
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Contents.objgen == (ref.number, ref.generation)
        assert pdf.pages[0].Contents.read_bytes() == (
            b"% original\n0 0 m 10 10 l S\n\n% nvert preservation probe\n"
        )


def test_comment_revision_preserves_contents_array(make_pdf: Callable[..., Path]) -> None:
    path = make_pdf(b"1 0 0 rg\n")
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, b"0 0 10 10 re f\n")
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(path.with_name("array.pdf"))
    source = path.with_name("array.pdf").read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        refs = tuple(item.objgen for item in pdf.pages[0].Contents)
        second_data = pdf.pages[0].Contents[1].read_bytes()

    candidate = append_comment_revision(
        source, ObjectRef(*refs[0]), hashlib.sha256(source).hexdigest()
    )

    with pikepdf.open(BytesIO(candidate)) as pdf:
        contents = pdf.pages[0].Contents
        assert tuple(item.objgen for item in contents) == refs
        assert contents[1].read_bytes() == second_data


def test_verifier_rejects_undeclared_stream_change(make_pdf: Callable[..., Path]) -> None:
    path = make_pdf(b"0 0 10 10 re f\n")
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, b"0 0 20 20 re S\n")
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(path.with_name("two-streams.pdf"))
    source = path.with_name("two-streams.pdf").read_bytes()
    with pikepdf.open(BytesIO(source)) as pdf:
        first_ref, second_ref = (ObjectRef(*item.objgen) for item in pdf.pages[0].Contents)
    first_candidate = append_comment_revision(source, first_ref, hashlib.sha256(source).hexdigest())
    candidate = append_comment_revision(
        first_candidate, second_ref, hashlib.sha256(first_candidate).hexdigest()
    )

    with pytest.raises(VerificationError, match="stream dictionary changed"):
        verify_comment_candidate(source, candidate, first_ref)


def test_verifier_rejects_changed_original_prefix(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())

    with pytest.raises(VerificationError, match="exact prefix"):
        verify_comment_candidate(source, b"X" + candidate[1:], ref)


def test_verifier_rejects_unmodified_content(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n").read_bytes()

    with pytest.raises(VerificationError, match="unexpected content"):
        verify_comment_candidate(source, source, _content_ref(source))


def test_verifier_rejects_catalog_change(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n").read_bytes()
    ref = _content_ref(source)
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    input_stream = BytesIO(candidate)
    reader = PdfFileReader(input_stream, strict=True)
    writer = _PreservationWriter(input_stream, reader)
    # pyHanko's generic setters are untyped; this is an independent test mutation.
    writer.root[generic.pdf_name("/Lang")] = generic.TextStringObject("zz")
    writer.update_root()  # type: ignore[no-untyped-call]
    output_stream = BytesIO()
    writer.write(output_stream)  # type: ignore[no-untyped-call]

    with pytest.raises(VerificationError, match="object changed"):
        verify_comment_candidate(source, output_stream.getvalue(), ref)


def test_comment_revision_rejects_changed_source(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()

    with pytest.raises(WriterError, match="source hash changed"):
        append_comment_revision(source, _content_ref(source), "0" * 64)


def test_comment_revision_rejects_non_content_stream(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf().read_bytes()

    with pytest.raises(WriterError, match="not a page content stream"):
        append_comment_revision(source, ObjectRef(1, 0), hashlib.sha256(source).hexdigest())
