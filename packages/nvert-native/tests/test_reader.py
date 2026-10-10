from pathlib import Path

import pytest
from nvert_native import inspect_file


def _make_pdf(path: Path) -> None:
    parts = [b"%PDF-1.4\n"]
    offsets = [0]
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 4 0 R >>",
        b"<< /Length 0 >>\nstream\n\nendstream",
    )
    for number, body in enumerate(objects, start=1):
        offsets.append(sum(map(len, parts)))
        parts.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = sum(map(len, parts))
    parts.extend((b"xref\n0 5\n0000000000 65535 f \n",))
    parts.extend(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    parts.append(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    path.write_bytes(b"".join(parts))


def test_native_reader_reports_structure_and_versions(tmp_path: Path) -> None:
    source = tmp_path / "one-page.pdf"
    _make_pdf(source)

    summary = inspect_file(str(source))

    assert summary.pdf_version == "1.4"
    assert summary.page_count == 1
    assert summary.approximate_object_count == 4
    assert not summary.encrypted
    assert summary.qpdf_version == "12.4.2"
    assert summary.lcms_version >= 2190
    with pytest.raises(AttributeError):
        summary.page_count = 2


def test_native_reader_rejects_invalid_input(tmp_path: Path) -> None:
    source = tmp_path / "invalid.pdf"
    source.write_bytes(b"not a PDF")

    with pytest.raises(RuntimeError):
        inspect_file(str(source))
