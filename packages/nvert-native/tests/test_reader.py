import zlib
from pathlib import Path

import pytest
from nvert_native import inspect_file, scan_stream


def _make_pdf(path: Path, content: bytes = b"", *, compress: bool = False) -> None:
    parts = [b"%PDF-1.4\n"]
    offsets = [0]
    stream = zlib.compress(content) if compress else content
    filter_entry = b" /Filter /FlateDecode" if compress else b""
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 4 0 R >>",
        f"<< /Length {len(stream)}".encode()
        + filter_entry
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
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


def test_native_scan_preserves_every_decoded_byte(tmp_path: Path) -> None:
    source = tmp_path / "lexical.pdf"
    content = b"% comment\r\n/Col#6fr 1.000 -0.0 (hello\\) world) Tj\n"
    _make_pdf(source, content)

    spans = scan_stream(str(source), 4, 0, 1024, 100)

    assert b"".join(span.raw for span in spans) == content
    assert all(span.object_number == 4 and span.generation == 0 for span in spans)
    assert all(span.length == len(span.raw) for span in spans)
    assert [(span.offset, span.length) for span in spans] == [
        (sum(len(item.raw) for item in spans[:index]), span.length)
        for index, span in enumerate(spans)
    ]
    assert any(span.kind == "comment" and span.raw == b"% comment" for span in spans)
    assert any(span.kind == "real" and span.raw == b"1.000" for span in spans)
    with pytest.raises(AttributeError):
        spans[0].offset = 10


def test_native_scan_rejects_limits(tmp_path: Path) -> None:
    source = tmp_path / "limits.pdf"
    _make_pdf(source, b"0 0 m 10 10 l S\n")

    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_stream(str(source), 4, 0, 1, 100)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_stream(str(source), 4, 0, 1024, 1)


def test_native_scan_limits_decoded_compressed_content(tmp_path: Path) -> None:
    source = tmp_path / "compressed.pdf"
    content = b"0 0 m 10 10 l S\n" * 100
    _make_pdf(source, content, compress=True)

    assert b"".join(span.raw for span in scan_stream(str(source), 4, 0, 4096, 3000)) == content
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_stream(str(source), 4, 0, len(content) - 1, 3000)


def test_native_scan_rejects_non_stream_reference(tmp_path: Path) -> None:
    source = tmp_path / "reference.pdf"
    _make_pdf(source)

    with pytest.raises(ValueError, match="referenced object is not a stream"):
        scan_stream(str(source), 3, 0, 1024, 100)


def test_native_scan_rejects_inline_images(tmp_path: Path) -> None:
    source = tmp_path / "inline.pdf"
    _make_pdf(source, b"BI /W 1 /H 1 ID \x00 EI\n")

    with pytest.raises(RuntimeError, match="UNSUPPORTED_INLINE_IMAGE"):
        scan_stream(str(source), 4, 0, 1024, 100)
