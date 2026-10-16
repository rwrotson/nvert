from collections.abc import Callable
from io import BytesIO

import pikepdf
import pytest

_CONTENT = b"1 0 0 rg 0 0 20 20 re f\n"


@pytest.fixture
def xref_stream_pdf() -> Callable[..., bytes]:
    """Build a one-page PDF whose single revision ends in a hand-written xref stream."""

    def factory(  # noqa: PLR0913 - each option forges one xref-stream detail
        *,
        xref_number: int = 5,
        size: int | None = None,
        xref_generation: int = 0,
        list_self: bool = True,
        content_generation: int = 0,
        catalog_extra: bytes = b"",
    ) -> bytes:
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
        count = len(bodies) + 1
        if list_self:
            assert xref_number == count, "a self-listed xref stream follows the last object"
            # PDFTron lists the xref stream itself, possibly under a nonzero generation.
            rows += b"\x01" + xref.to_bytes(4, "big") + bytes([xref_generation])
            count += 1
        data += (
            b"%d %d obj\n<< /Type /XRef /Size %d /Index [0 %d] /W [1 4 1] /Root 1 0 R"
            b" /Length %d >>\nstream\n"
            % (xref_number, xref_generation, size or xref_number + 1, count, len(rows))
            + rows
            + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % xref
        )
        return bytes(data)

    return factory


@pytest.fixture
def dropped_trailer_entry_pdf() -> Callable[[bytes, bytes], bytes]:
    """Add an entry to a PDF's last trailer, then append a revision whose trailer omits it."""

    def factory(source: bytes, entry: bytes) -> bytes:
        head, tail = source.rsplit(b"trailer", 1)
        with_entry = head + b"trailer" + tail.replace(b"<<", b"<< " + entry, 1)
        with pikepdf.open(BytesIO(source)) as pdf:
            root = pdf.Root.objgen
            size = int(pdf.trailer.Size)
        previous_xref = int(with_entry.rsplit(b"startxref", 1)[1].split()[0])
        catalog_offset = len(with_entry)
        catalog = with_entry[with_entry.index(b"%d %d obj" % root) :]
        catalog = catalog[: catalog.index(b"endobj") + len(b"endobj")] + b"\n"
        return (
            with_entry
            + catalog
            + b"xref\n%d 1\n%010d %05d n \n" % (root[0], catalog_offset, root[1])
            + b"trailer\n<< /Size %d /Root %d %d R /Prev %d >>\nstartxref\n%d\n%%%%EOF\n"
            % (size, *root, previous_xref, catalog_offset + len(catalog))
        )

    return factory


type ResourceBuilder = Callable[[pikepdf.Pdf], pikepdf.Dictionary]


@pytest.fixture
def content_pdf() -> Callable[..., bytes]:
    """Build PDF bytes whose pages have the given Contents streams and resources."""

    def factory(
        *contents: bytes,
        pages: tuple[tuple[bytes, ...], ...] | None = None,
        resources: ResourceBuilder | None = None,
    ) -> bytes:
        pdf = pikepdf.new()
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
        shared = resources(pdf) if resources is not None else pikepdf.Dictionary(Font={"/F1": font})
        for page_contents in pages if pages is not None else (contents,):
            page = pdf.add_blank_page(page_size=(100, 100))
            page.obj.Resources = shared
            page.obj.Contents = pikepdf.Array([pdf.make_stream(item) for item in page_contents])
        output = BytesIO()
        pdf.save(output)
        return output.getvalue()

    return factory
