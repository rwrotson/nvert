import hashlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from pyhanko.pdf_utils.misc import PdfStrictReadError
from pypdf import PdfReader

from nvert.services.pdf_v2 import inspect_document, readers
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode
from nvert.services.pdf_v2.publish import publish_comment_probe
from nvert.services.pdf_v2.readers import strict_pyhanko_reader
from nvert.services.pdf_v2.types import ObjectRef


def test_self_declared_xref_generation_is_qualified(
    tmp_path: Path, xref_stream_pdf: Callable[..., bytes]
) -> None:
    source = tmp_path / "pdftron.pdf"
    source.write_bytes(xref_stream_pdf(xref_generation=1))
    destination = tmp_path / "output.pdf"
    original = source.read_bytes()

    inventory = inspect_document(source)
    publish_comment_probe(
        source, destination, hashlib.sha256(original).hexdigest(), ObjectRef(4, 0)
    )

    assert inventory.self_declared_xref_generations == (ObjectRef(5, 1),)
    assert destination.read_bytes().startswith(original)


def test_reader_stays_strict_after_skipping_the_generation_check(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    reader, declared = strict_pyhanko_reader(BytesIO(xref_stream_pdf(xref_generation=1)))

    assert declared == (ObjectRef(5, 1),)
    assert reader.strict


@pytest.mark.parametrize("xref_generation", [0, 1], ids=["ordinary-object", "with-xref-stream"])
def test_ordinary_orphaned_generation_with_consistent_references_is_accepted(
    tmp_path: Path, xref_stream_pdf: Callable[..., bytes], xref_generation: int
) -> None:
    source = tmp_path / "orphaned.pdf"
    source.write_bytes(xref_stream_pdf(xref_generation=xref_generation, content_generation=1))

    inventory = inspect_document(source)

    assert inventory.page_contents[0].streams == (ObjectRef(4, 1),)


def test_orphaned_generation_with_a_conflicting_reference_is_rejected(
    tmp_path: Path, xref_stream_pdf: Callable[..., bytes]
) -> None:
    # A second reference names generation 0, so readers could resolve different objects.
    source = tmp_path / "conflict.pdf"
    source.write_bytes(
        xref_stream_pdf(xref_generation=0, content_generation=1, catalog_extra=b"/X 4 0 R ")
    )

    with pytest.raises(InspectionError, match="orphaned generation") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.MALFORMED_INPUT


def test_referenced_self_declared_xref_stream_is_rejected(
    tmp_path: Path, xref_stream_pdf: Callable[..., bytes]
) -> None:
    source = tmp_path / "referenced.pdf"
    source.write_bytes(xref_stream_pdf(xref_generation=1, catalog_extra=b"/Extra 5 1 R "))

    with pytest.raises(InspectionError, match="self-declared xref stream") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_other_strict_errors_propagate(
    monkeypatch: pytest.MonkeyPatch, xref_stream_pdf: Callable[..., bytes]
) -> None:
    def failing(stream: BytesIO, strict: bool = True) -> object:
        raise PdfStrictReadError("Expected endobj marker")

    monkeypatch.setattr(readers, "PdfFileReader", failing)

    with pytest.raises(PdfStrictReadError, match="endobj"):
        strict_pyhanko_reader(BytesIO(xref_stream_pdf(xref_generation=1)))


def test_unreadable_input_has_no_safe_higher_generations() -> None:
    assert readers._higher_generations(b"%PDF-1.7\nnot a pdf", "") is None


def test_numbers_live_in_two_generations_are_ambiguous() -> None:
    class _Reader:
        def __init__(self) -> None:
            self.xref = {0: {5: 100, 6: 200}, 1: {5: 300}}

    reader = cast(PdfReader, _Reader())

    assert readers._in_other_generation(reader, ObjectRef(5, 1))
    assert not readers._in_other_generation(reader, ObjectRef(6, 0))


def test_tables_numbered_off_by_one_are_detected() -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(10, 10))
    output = BytesIO()
    pdf.save(output, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    data = output.getvalue()
    table = data.index(b"\nxref\n") + len(b"\nxref\n")
    count = data[table:].split(b"\n", 1)[0].split()[1]
    shifted = data[:table] + b"1 " + count + data[table + len(b"0 ") + len(count) :]

    assert not readers._misnumbered_table(data)
    assert readers._misnumbered_table(shifted)
