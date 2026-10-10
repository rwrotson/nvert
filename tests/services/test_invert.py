from collections.abc import Callable
from pathlib import Path

import pytest

from nvert.services.errors import DocumentError, InputNotFoundError, UnsupportedFormatError
from nvert.services.invert import default_output_path, run_invert
from nvert.services.modes import ImageMode

type PdfFactory = Callable[..., Path]


def test_default_output_path_appends_suffix() -> None:
    assert default_output_path(Path("dir/report.pdf")) == Path("dir/report_inverted.pdf")


def test_run_invert_writes_default_output(make_pdf: PdfFactory) -> None:
    source = make_pdf(b"0.5 g")
    result = run_invert(source, None, ImageMode.decode)
    assert result.output == default_output_path(source)
    assert result.output.is_file()
    assert result.images == ImageMode.decode


def test_run_invert_writes_explicit_output(make_pdf: PdfFactory, tmp_path: Path) -> None:
    dest = tmp_path / "out.pdf"
    result = run_invert(make_pdf(), dest, ImageMode.skip)
    assert result.output == dest
    assert dest.is_file()


def test_run_invert_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(InputNotFoundError, match="file not found"):
        run_invert(tmp_path / "missing.pdf", None, ImageMode.skip)


def test_run_invert_rejects_directory(tmp_path: Path) -> None:
    with pytest.raises(InputNotFoundError):
        run_invert(tmp_path, None, ImageMode.skip)


def test_run_invert_rejects_unsupported_format(tmp_path: Path) -> None:
    source = tmp_path / "doc.docx"
    source.write_bytes(b"not a docx")
    with pytest.raises(UnsupportedFormatError):
        run_invert(source, None, ImageMode.skip)


def test_run_invert_reports_corrupt_pdf(tmp_path: Path) -> None:
    source = tmp_path / "bad.pdf"
    source.write_bytes(b"garbage")
    with pytest.raises(DocumentError, match="cannot process"):
        run_invert(source, None, ImageMode.skip)


def test_run_invert_reports_unwritable_output(make_pdf: PdfFactory, tmp_path: Path) -> None:
    with pytest.raises(DocumentError, match="cannot process"):
        run_invert(make_pdf(), tmp_path / "missing-dir" / "out.pdf", ImageMode.skip)
