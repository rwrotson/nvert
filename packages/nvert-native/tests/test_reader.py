import zlib
from pathlib import Path

import pytest
from nvert_native import (
    ScanPolicy,
    inspect_file,
    scan_object_stream,
    scan_page,
    scan_page_contents,
    scan_stream,
)


def _make_pdf(
    path: Path,
    content: bytes = b"",
    *,
    compress: bool = False,
    streams: tuple[bytes, ...] | None = None,
) -> None:
    parts = [b"%PDF-1.4\n"]
    offsets = [0]
    contents = (content,) if streams is None else streams
    content_ref = (
        b"4 0 R"
        if streams is None
        else b"["
        + b" ".join(f"{index} 0 R".encode() for index in range(4, 4 + len(contents)))
        + b"]"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents " + content_ref + b" >>",
    ]
    for item in contents:
        stream = zlib.compress(item) if compress else item
        filter_entry = b" /Filter /FlateDecode" if compress else b""
        objects.append(
            f"<< /Length {len(stream)}".encode()
            + filter_entry
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )
    for number, body in enumerate(objects, start=1):
        offsets.append(sum(map(len, parts)))
        parts.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = sum(map(len, parts))
    parts.append(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    parts.extend(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    parts.append(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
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


def test_typed_scan_policy_bounds_page_and_object_scans(tmp_path: Path) -> None:
    source = tmp_path / "bounded.pdf"
    content = b"0 0 m 10 10 l S\n"
    _make_pdf(source, content)
    defaults = ScanPolicy()

    assert defaults.max_decoded_bytes == 4 * 1024 * 1024
    assert defaults.max_tokens == 250_000
    assert defaults.max_streams == 64
    assert b"".join(span.raw for span in scan_page(str(source), 0)) == content
    assert b"".join(span.raw for span in scan_object_stream(str(source), 4, 0)) == content
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_page(str(source), 0, ScanPolicy(max_decoded_bytes=1))
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_object_stream(str(source), 4, 0, ScanPolicy(max_tokens=1))
    with pytest.raises(ValueError, match="positive"):
        ScanPolicy(max_streams=0)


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


def test_page_contents_preserve_stream_ownership(tmp_path: Path) -> None:
    source = tmp_path / "array.pdf"
    streams = (b"1 0 0 rg\n", b"", b" 0 0 10 10 re f\n")
    _make_pdf(source, streams=streams)

    spans = scan_page_contents(str(source), 0, 1024, 100, 3)

    assert b"".join(span.raw for span in spans) == b"".join(streams)
    assert {span.object_number for span in spans} == {4, 6}
    assert all(span.generation == 0 for span in spans)
    assert b"".join(span.raw for span in spans if span.object_number == 4) == streams[0]
    assert b"".join(span.raw for span in spans if span.object_number == 6) == streams[2]
    assert all(
        span.offset
        == sum(len(item.raw) for item in spans[:index] if item.object_number == span.object_number)
        for index, span in enumerate(spans)
    )


def test_page_contents_reject_token_crossing_stream_boundary(tmp_path: Path) -> None:
    source = tmp_path / "split-token.pdf"
    _make_pdf(source, streams=(b"1", b".000 0 0 rg\n"))

    with pytest.raises(RuntimeError, match="token crosses content stream boundary"):
        scan_page_contents(str(source), 0, 1024, 100, 2)


def test_page_contents_enforce_aggregate_limits(tmp_path: Path) -> None:
    source = tmp_path / "limits-array.pdf"
    _make_pdf(source, streams=(b"0 0 m\n", b"10 10 l S\n"), compress=True)

    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: page content streams"):
        scan_page_contents(str(source), 0, 1024, 100, 1)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: decoded stream bytes"):
        scan_page_contents(str(source), 0, 10, 100, 2)
    with pytest.raises(RuntimeError, match="RESOURCE_LIMIT: content tokens"):
        scan_page_contents(str(source), 0, 1024, 1, 2)


def test_page_contents_handle_empty_array_and_invalid_page(tmp_path: Path) -> None:
    source = tmp_path / "empty-array.pdf"
    _make_pdf(source, streams=())

    assert scan_page_contents(str(source), 0, 1024, 100, 1) == []
    with pytest.raises(ValueError, match="page index is outside"):
        scan_page_contents(str(source), 1, 1024, 100, 1)
