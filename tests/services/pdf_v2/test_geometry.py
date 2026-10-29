from decimal import Decimal
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import geometry
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.types import Box, PageGeometry, PageGroup

_ONE = Decimal(1)


def _document(page: dict[str, object], pages_node: dict[str, object] | None = None) -> bytes:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(100, 100))
    node = pdf.pages[0].obj
    for key, value in (pages_node or {}).items():
        pdf.Root.Pages[key] = value
    for key, value in page.items():
        if value is None:
            del node[key]
        else:
            node[key] = value
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _geometry(page: dict[str, object], pages_node: dict[str, object] | None = None) -> object:
    return inspect_bytes(_document(page, pages_node)).page_geometry[0]


def _box(x0: str | int, y0: str | int, x1: str | int, y1: str | int) -> Box:
    return (Decimal(x0), Decimal(y0), Decimal(x1), Decimal(y1))


def test_default_page_geometry() -> None:
    assert _geometry({}) == PageGeometry(
        media_box=_box(0, 0, 100, 100),
        crop_box=_box(0, 0, 100, 100),
        rotate=0,
        user_unit=_ONE,
        group=None,
    )


def test_boxes_and_rotation_inherit_from_the_page_tree() -> None:
    result = _geometry(
        {"/MediaBox": None},
        {
            "/MediaBox": pikepdf.Array([0, 0, 300, 200]),
            "/CropBox": pikepdf.Array([10, 10, 290, 190]),
            "/Rotate": 90,
        },
    )

    assert isinstance(result, PageGeometry)
    assert result.media_box == _box(0, 0, 300, 200)
    assert result.crop_box == _box(10, 10, 290, 190)
    assert result.rotate == 90


def test_page_entries_override_inherited_ones() -> None:
    result = _geometry(
        {"/MediaBox": pikepdf.Array([0, 0, 50, 50]), "/Rotate": 0},
        {"/MediaBox": pikepdf.Array([0, 0, 300, 200]), "/Rotate": 90},
    )

    assert isinstance(result, PageGeometry)
    assert result.media_box == _box(0, 0, 50, 50)
    assert result.rotate == 0


def test_boxes_keep_exact_coordinates_and_normalize_corners() -> None:
    result = _geometry(
        {
            "/MediaBox": pikepdf.Array([Decimal("612.5"), Decimal("-0.25"), -100, 792]),
            "/CropBox": pikepdf.Array([0, 0, 1000, 1000]),
        }
    )

    assert isinstance(result, PageGeometry)
    assert result.media_box == _box(-100, "-0.25", "612.5", 792)
    assert result.crop_box == _box(0, 0, "612.5", 792)


@pytest.mark.parametrize(
    "crop",
    [pikepdf.Array([0, 0, 100]), pikepdf.Array([0, 0, 100, pikepdf.Name.X]), pikepdf.Name.X],
)
def test_invalid_crop_boxes_show_the_media_box(crop: object) -> None:
    result = _geometry({"/CropBox": crop})

    assert isinstance(result, PageGeometry)
    assert result.crop_box == result.media_box


@pytest.mark.parametrize(("rotate", "expected"), [(450, 90), (-90, 270), (180, 180), (0, 0)])
def test_rotation_is_normalized(rotate: int, expected: int) -> None:
    result = _geometry({"/Rotate": rotate})

    assert isinstance(result, PageGeometry)
    assert result.rotate == expected


@pytest.mark.parametrize(
    "page",
    [
        {"/Rotate": 45},
        {"/Rotate": Decimal("90.0")},
        {"/Rotate": True},
        {"/MediaBox": None},
        {"/MediaBox": pikepdf.Array([0, 0, 0, 10])},
        {"/MediaBox": pikepdf.Array([0, 0, 10, pikepdf.Name.X])},
        {"/MediaBox": pikepdf.Array([0, 0, 10])},
        {"/MediaBox": pikepdf.Array([0, 0, 10, True])},
        {"/CropBox": pikepdf.Array([200, 200, 300, 300])},
        {"/UserUnit": 0},
        {"/UserUnit": pikepdf.Name.X},
    ],
)
def test_invalid_geometry_is_unavailable(page: dict[str, object]) -> None:
    assert _geometry(page) is None


def _raw_pdf(page_entries: bytes, *extra: bytes) -> bytes:
    """Write a one-page PDF with literal page entries and extra objects numbered from 4."""
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R " + page_entries + b" >>",
        *extra,
    ]
    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(bodies) + 1)
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(bodies) + 1,
        xref,
    )
    return bytes(data)


def test_indirect_box_coordinates_resolve() -> None:
    source = _raw_pdf(b"/MediaBox [0 0 4 0 R 60]", b"50")

    result = inspect_bytes(source).page_geometry[0]

    assert isinstance(result, PageGeometry)
    assert result.media_box == _box(0, 0, 50, 60)


def test_user_unit_is_a_page_entry() -> None:
    result = _geometry({"/UserUnit": Decimal("2.5")})
    inherited = _geometry({}, {"/UserUnit": 3})

    assert isinstance(result, PageGeometry)
    assert result.user_unit == Decimal("2.5")
    assert isinstance(inherited, PageGeometry)
    assert inherited.user_unit == _ONE


@pytest.mark.parametrize(
    ("group", "expected"),
    [
        (
            pikepdf.Dictionary(S=pikepdf.Name.Transparency),
            PageGroup(space=None, space_present=False, knockout=False),
        ),
        (
            pikepdf.Dictionary(S=pikepdf.Name.Transparency, CS=pikepdf.Name.DeviceRGB, K=True),
            PageGroup(space="/DeviceRGB", space_present=True, knockout=True),
        ),
        (
            pikepdf.Dictionary(CS=pikepdf.Array([pikepdf.Name.ICCBased]), K=False),
            PageGroup(space="/ICCBased", space_present=True, knockout=False),
        ),
        (
            pikepdf.Dictionary(CS=pikepdf.Array([pikepdf.Name.CalRGB, pikepdf.Dictionary()])),
            PageGroup(space="/CalRGB", space_present=True, knockout=False),
        ),
        (
            pikepdf.Dictionary(CS=pikepdf.Array([1])),
            PageGroup(space=None, space_present=True, knockout=False),
        ),
        (
            pikepdf.Dictionary(CS=pikepdf.Array([])),
            PageGroup(space=None, space_present=True, knockout=False),
        ),
        (pikepdf.Name.X, None),
    ],
)
def test_page_group_properties(group: object, expected: PageGroup | None) -> None:
    result = _geometry({"/Group": group})

    assert isinstance(result, PageGeometry)
    assert result.group == expected


def test_disagreeing_parsers_reject_the_input(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _document({})
    views = iter(
        [
            geometry._View(
                (0.0, 0.0, 1.0, 1.0), None, crop_present=False, rotate=0, unit=1.0, group=None
            ),
            geometry._View(
                (0.0, 0.0, 2.0, 1.0), None, crop_present=False, rotate=0, unit=1.0, group=None
            ),
        ]
    )
    monkeypatch.setattr(geometry, "_view", lambda _entries: next(views))

    with pytest.raises(InspectionError) as error:
        inspect_bytes(source)

    assert error.value.code is RejectionCode.PARSER_DISAGREEMENT


@pytest.mark.parametrize(
    ("first", "second", "agree"),
    [
        (None, None, True),
        ((0.0, 0.0, 1.0, 1.0), None, False),
        ((0.0, 0.0, 1.0, 1.0), (0.0, 0.0, 1.0 + 1e-12, 1.0), True),
        (1.0, 1.5, False),
    ],
)
def test_close_compares_boxes_and_units(
    first: tuple[float, ...] | float | None, second: tuple[float, ...] | float | None, agree: bool
) -> None:
    assert geometry._close(first, second) is agree  # type: ignore[arg-type]
