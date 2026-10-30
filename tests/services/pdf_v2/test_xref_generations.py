import hashlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from pyhanko.pdf_utils import xref as pyhanko_xref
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


def test_xref_text_inside_a_stream_is_not_normalized() -> None:
    content = b"xref\n0 1\n0000000000 65536 f \ntrailer\n<< /Size 0 >>\n"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(10, 10))
        page.Contents = pdf.make_stream(content)
        output = BytesIO()
        pdf.save(
            output, compress_streams=False, object_stream_mode=pikepdf.ObjectStreamMode.disable
        )
    source = output.getvalue()

    assert readers.normalized_for_strict_parsing(source) == source


def test_truncated_xref_count_does_not_allocate_declared_entries() -> None:
    entries, end = readers._table_entries(bytearray(b"0 1000000000\n"), 0)

    assert entries == []
    assert end > len(b"0 1000000000\n")


def test_nested_xref_reader_context_restores_outer_check() -> None:
    original = pyhanko_xref._check_freed_refs
    with readers._tolerant_freed_refs():
        with readers._tolerant_freed_refs():
            pass
        assert pyhanko_xref._check_freed_refs is readers._later_dead_frees_as_generation_one
    assert pyhanko_xref._check_freed_refs is original


def test_parallel_reader_calls_restore_global_check(
    xref_stream_pdf: Callable[..., bytes],
) -> None:
    source = xref_stream_pdf(xref_generation=1)
    original = pyhanko_xref._check_freed_refs

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: strict_pyhanko_reader(BytesIO(source))[1], range(8)))

    assert results == [(ObjectRef(5, 1),)] * 8
    assert pyhanko_xref._check_freed_refs is original
