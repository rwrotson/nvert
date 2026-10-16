import hashlib
from io import BytesIO
from pathlib import Path

import pytest
from pyhanko.pdf_utils.misc import PdfStrictReadError

from nvert.services.pdf_v2 import inspect_document, readers
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode
from nvert.services.pdf_v2.publish import publish_comment_probe
from nvert.services.pdf_v2.readers import strict_pyhanko_reader
from nvert.services.pdf_v2.types import ObjectRef

_CONTENT = b"1 0 0 rg 0 0 20 20 re f\n"


def _xref_generation_pdf(
    *, xref_generation: int = 1, content_generation: int = 0, catalog_extra: bytes = b""
) -> bytes:
    """Build an xref-stream PDF whose stream (object 5) lists itself, as PDFTron writes it."""
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R " + catalog_extra + b">>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 50 50] /Contents 4 %d R >>"
        % content_generation,
        4: b"<< /Length %d >>\nstream\n" % len(_CONTENT) + _CONTENT + b"endstream",
    }
    generations = {4: content_generation}
    data = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    rows = bytearray(b"\x00\x00\x00\x00\x00\xff")
    for number, body in bodies.items():
        generation = generations.get(number, 0)
        rows += b"\x01" + len(data).to_bytes(4, "big") + bytes([generation])
        data += b"%d %d obj\n" % (number, generation) + body + b"\nendobj\n"
    xref = len(data)
    rows += b"\x01" + xref.to_bytes(4, "big") + bytes([xref_generation])
    data += (
        b"5 %d obj\n<< /Type /XRef /Size 6 /Index [0 6] /W [1 4 1] /Root 1 0 R /Length %d >>\n"
        b"stream\n"
        % (xref_generation, len(rows))
        + rows
        + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % xref
    )
    return bytes(data)


def test_self_declared_xref_generation_is_qualified(tmp_path: Path) -> None:
    source = tmp_path / "pdftron.pdf"
    source.write_bytes(_xref_generation_pdf())
    destination = tmp_path / "output.pdf"
    original = source.read_bytes()

    inventory = inspect_document(source)
    publish_comment_probe(
        source, destination, hashlib.sha256(original).hexdigest(), ObjectRef(4, 0)
    )

    assert inventory.self_declared_xref_generations == (ObjectRef(5, 1),)
    assert destination.read_bytes().startswith(original)


def test_reader_stays_strict_after_skipping_the_generation_check() -> None:
    reader, declared = strict_pyhanko_reader(BytesIO(_xref_generation_pdf()))

    assert declared == (ObjectRef(5, 1),)
    assert reader.strict


@pytest.mark.parametrize(
    ("xref_generation", "content_generation"),
    [(0, 1), (1, 1)],
    ids=["ordinary-object", "ordinary-and-xref-stream"],
)
def test_orphaned_generation_on_ordinary_object_is_rejected(
    tmp_path: Path, xref_generation: int, content_generation: int
) -> None:
    source = tmp_path / "orphaned.pdf"
    source.write_bytes(
        _xref_generation_pdf(xref_generation=xref_generation, content_generation=content_generation)
    )

    with pytest.raises(InspectionError, match="orphaned generation") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.MALFORMED_INPUT


def test_referenced_self_declared_xref_stream_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "referenced.pdf"
    source.write_bytes(_xref_generation_pdf(catalog_extra=b"/Extra 5 1 R "))

    with pytest.raises(InspectionError, match="self-declared xref stream") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_other_strict_errors_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(stream: BytesIO, strict: bool = True) -> object:
        raise PdfStrictReadError("Expected endobj marker")

    monkeypatch.setattr(readers, "PdfFileReader", failing)

    with pytest.raises(PdfStrictReadError, match="endobj"):
        strict_pyhanko_reader(BytesIO(_xref_generation_pdf()))


def test_unreadable_input_declares_no_xref_generations() -> None:
    assert readers._self_declared_xref_generations(b"%PDF-1.7\nnot a pdf", "") == ()
