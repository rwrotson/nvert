from collections.abc import Callable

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
