import itertools
import struct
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


_D50 = (0.9642, 1.0, 0.8249)
# sRGB primaries adapted to D50, as in common v2 display profiles.
_SRGB_COLORANTS = (
    (0.4361, 0.2225, 0.0139),
    (0.3851, 0.7169, 0.0971),
    (0.1431, 0.0606, 0.7141),
)


def _s15(value: float) -> bytes:
    return struct.pack(">i", round(value * 65536))


def _xyz_tag(values: tuple[float, float, float]) -> bytes:
    return b"XYZ \0\0\0\0" + b"".join(_s15(item) for item in values)


def _gamma_tag(gamma: float) -> bytes:
    return b"curv\0\0\0\0" + struct.pack(">IH", 1, round(gamma * 256)) + b"\0\0"


def build_icc_profile(channels: int, gamma: float = 2.2, *, saturation: float = 1.0) -> bytes:
    """Build a minimal v2 matrix/TRC display profile with one gamma for every channel.

    A saturation below 1 mixes each sRGB colorant toward a third of the white point, which keeps
    white and narrows the gamut.
    """
    tags: list[tuple[bytes, bytes]] = [(b"wtpt", _xyz_tag(_D50))]
    if channels == 1:
        tags.append((b"kTRC", _gamma_tag(gamma)))
    else:
        names = (b"rXYZ", b"gXYZ", b"bXYZ")
        colorants = [
            (
                saturation * x + (1 - saturation) * _D50[0] / 3,
                saturation * y + (1 - saturation) * _D50[1] / 3,
                saturation * z + (1 - saturation) * _D50[2] / 3,
            )
            for x, y, z in _SRGB_COLORANTS
        ]
        tags += [(name, _xyz_tag(value)) for name, value in zip(names, colorants, strict=True)]
        tags += [(name, _gamma_tag(gamma)) for name in (b"rTRC", b"gTRC", b"bTRC")]
    offset = 128 + 4 + 12 * len(tags)
    table, data = bytearray(struct.pack(">I", len(tags))), bytearray()
    for name, body in tags:
        table += name + struct.pack(">II", offset + len(data), len(body))
        data += body + b"\0" * (-len(body) % 4)
    header = (
        struct.pack(">I4sI", 128 + len(table) + len(data), b"\0" * 4, 0x02100000)
        + b"mntr"
        + (b"GRAY" if channels == 1 else b"RGB ")
        + b"XYZ "
        + b"\0" * 12
        + b"acsp"
        + b"\0" * 28
        + b"".join(_s15(item) for item in _D50)
        + b"\0" * 48
    )
    return header + bytes(table) + bytes(data)


@pytest.fixture
def icc_profile() -> Callable[..., bytes]:
    """Build minimal matrix/TRC ICC profiles for one or three channels."""
    return build_icc_profile


def _srgb_to_lab(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """Convert encoded sRGB to D50 Lab with the Bradford adaptation."""
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    # Linear sRGB to D50 XYZ, Bradford-adapted.
    matrix = (
        (0.4360747, 0.3850649, 0.1430804),
        (0.2225045, 0.7168786, 0.0606169),
        (0.0139322, 0.0971045, 0.7141733),
    )
    x, y, z = (sum(m * c for m, c in zip(row, linear, strict=True)) for row in matrix)

    def f(t: float) -> float:
        return t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29

    fx, fy, fz = f(x / _D50[0]), f(y / _D50[1]), f(z / _D50[2])
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def _lab_to_srgb(lab: tuple[float, float, float]) -> tuple[float, float, float]:
    """Convert D50 Lab to encoded sRGB, clamped."""
    lightness, a, b = lab
    fy = (lightness + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200

    def g(t: float) -> float:
        return t**3 if t > 6 / 29 else 3 * (6 / 29) ** 2 * (t - 4 / 29)

    xyz = (_D50[0] * g(fx), _D50[1] * g(fy), _D50[2] * g(fz))
    inverse = (
        (3.1338561, -1.6168667, -0.4906146),
        (-0.9787684, 1.9161415, 0.0334540),
        (0.0719453, -0.2289914, 1.4052427),
    )
    linear = [sum(m * c for m, c in zip(row, xyz, strict=True)) for row in inverse]
    encoded = [
        12.92 * c if c <= 0.0031308 else 1.055 * max(c, 0) ** (1 / 2.4) - 0.055 for c in linear
    ]
    return tuple(min(max(c, 0.0), 1.0) for c in encoded)  # type: ignore[return-value]


def _lab_u16(lab: tuple[float, float, float]) -> bytes:
    lightness, a, b = lab
    values = (lightness * 0xFF00 / 100, (a + 128) * 256, (b + 128) * 256)
    return b"".join(struct.pack(">H", round(min(max(v, 0), 0xFFFF))) for v in values)


def _lut16(inputs: int, outputs: int, grid: int, clut: bytes) -> bytes:
    identity = b"".join(_s15(v) for v in (1, 0, 0, 0, 1, 0, 0, 0, 1))
    tables_in = struct.pack(">HH", 0, 0xFFFF) * inputs
    tables_out = struct.pack(">HH", 0, 0xFFFF) * outputs
    return (
        b"mft2\0\0\0\0"
        + bytes([inputs, outputs, grid, 0])
        + identity
        + struct.pack(">HH", 2, 2)
        + tables_in
        + clut
        + tables_out
    )


def build_cmyk_profile(grid: int = 5, inverse_grid: int = 9) -> bytes:
    """Build a v2 CMYK output profile whose screen color is R = (1 - C)(1 - K) and so on."""
    steps = [i / (grid - 1) for i in range(grid)]
    forward = b"".join(
        _lab_u16(_srgb_to_lab(((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))))
        for c, m, y, k in itertools.product(steps, repeat=4)
    )
    codes = [round(i * 0xFFFF / (inverse_grid - 1)) for i in range(inverse_grid)]
    inverse = b"".join(
        b"".join(
            struct.pack(">H", round((1 - v) * 0xFFFF))
            for v in _lab_to_srgb((lc * 100 / 0xFF00, ac / 256 - 128, bc / 256 - 128))
        )
        + struct.pack(">H", 0)
        for lc, ac, bc in itertools.product(codes, repeat=3)
    )
    tags = [
        (b"wtpt", _xyz_tag(_D50)),
        (b"A2B0", _lut16(4, 3, grid, forward)),
        (b"B2A0", _lut16(3, 4, inverse_grid, inverse)),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table, data = bytearray(struct.pack(">I", len(tags))), bytearray()
    for name, body in tags:
        table += name + struct.pack(">II", offset + len(data), len(body))
        data += body + b"\0" * (-len(body) % 4)
    header = (
        struct.pack(">I4sI", 128 + len(table) + len(data), b"\0" * 4, 0x02100000)
        + b"prtrCMYKLab "
        + b"\0" * 12
        + b"acsp"
        + b"\0" * 28
        + b"".join(_s15(item) for item in _D50)
        + b"\0" * 48
    )
    return header + bytes(table) + bytes(data)


@pytest.fixture(scope="session")
def cmyk_profile() -> bytes:
    """Return a synthetic LUT-based CMYK output profile."""
    return build_cmyk_profile()
