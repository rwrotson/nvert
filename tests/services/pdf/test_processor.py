from collections.abc import Callable
from pathlib import Path

import pikepdf
import pytest

from nvert.services.modes import ImageMode
from nvert.services.pdf import PdfProcessor

type PdfFactory = Callable[..., Path]
type ImageFactory = Callable[..., pikepdf.Stream]


def _numbers(operands: list[pikepdf.Object]) -> list[float] | None:
    try:
        return [float(o) for o in operands]
    except TypeError, ValueError:
        return None


def _instructions(stream: pikepdf.Page | pikepdf.Object) -> list[tuple[str, list[float]]]:
    result: list[tuple[str, list[float]]] = []
    for instruction in pikepdf.parse_content_stream(stream):
        numbers = _numbers(list(instruction.operands))
        if numbers is not None:
            result.append((str(instruction.operator), numbers))
    return result


def _last(stream: pikepdf.Page | pikepdf.Object, op: str) -> list[float]:
    return [values for name, values in _instructions(stream) if name == op][-1]


def _invert(source: Path, images: ImageMode = ImageMode.skip) -> Path:
    dest = source.with_name(f"{source.stem}-out.pdf")
    PdfProcessor().invert(source, dest, images=images)
    return dest


@pytest.mark.parametrize(
    ("content", "op", "expected"),
    [
        (b"0.2 g 10 10 100 100 re f", "g", [0.8]),
        (b"0.2 0.5 0.8 rg 10 10 100 100 re f", "rg", [0.8, 0.5, 0.2]),
        (b"1 0 0 RG 10 10 m 200 200 l S", "RG", [0.0, 1.0, 1.0]),
    ],
)
def test_page_colors_are_inverted(
    make_pdf: PdfFactory, content: bytes, op: str, expected: list[float]
) -> None:
    with pikepdf.open(_invert(make_pdf(content))) as pdf:
        assert _last(pdf.pages[0], op) == pytest.approx(expected, abs=1e-4)


def test_black_background_covers_media_box(make_pdf: PdfFactory) -> None:
    with pikepdf.open(_invert(make_pdf(b"BT /F1 12 Tf (Hi) Tj ET"))) as pdf:
        instructions = _instructions(pdf.pages[0])
    assert instructions[:4] == [
        ("q", []),
        ("g", [0.0]),
        ("re", [0.0, 0.0, 612.0, 792.0]),
        ("f", []),
    ]


def test_double_inversion_restores_colors(make_pdf: PdfFactory) -> None:
    source = make_pdf(b"0.3 0.6 0.9 rg 0 0 10 10 re f")
    twice = _invert(_invert(source))
    with pikepdf.open(twice) as pdf:
        assert _last(pdf.pages[0], "rg") == pytest.approx([0.3, 0.6, 0.9], abs=1e-3)


def test_page_without_resources_is_processed(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    del pdf.pages[0].obj["/Resources"]
    source = tmp_path / "bare.pdf"
    pdf.save(source)
    with pikepdf.open(_invert(source)) as out:
        assert len(out.pages) == 1


def test_image_modes_reach_page_images(make_pdf: PdfFactory, make_image: ImageFactory) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = make_image(pdf, bytes([100] * 4), width=2, height=2)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im1=pdf.make_indirect(image)))

    source = make_pdf(b"/Im1 Do", resources=resources)
    with pikepdf.open(_invert(source, ImageMode.pixels)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im1.read_bytes() == bytes([155] * 4)
    with pikepdf.open(_invert(source, ImageMode.decode)) as pdf:
        assert list(pdf.pages[0].Resources.XObject.Im1.Decode) == [1, 0]
    with pikepdf.open(_invert(source, ImageMode.skip)) as pdf:
        assert "/Decode" not in pdf.pages[0].Resources.XObject.Im1


def test_nested_form_xobjects_are_inverted(make_pdf: PdfFactory) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        inner = pikepdf.Stream(pdf, b"0.1 g")
        inner.Subtype = pikepdf.Name.Form
        outer = pikepdf.Stream(pdf, b"0.4 g /Inner Do")
        outer.Subtype = pikepdf.Name.Form
        outer.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Inner=pdf.make_indirect(inner))
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Outer=pdf.make_indirect(outer)))

    with pikepdf.open(_invert(make_pdf(b"/Outer Do", resources=resources))) as pdf:
        outer = pdf.pages[0].Resources.XObject.Outer
        assert _last(outer, "g") == pytest.approx([0.6])
        assert _last(outer.Resources.XObject.Inner, "g") == pytest.approx([0.9])


def test_shared_xobject_is_inverted_once(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    form = pikepdf.Stream(pdf, b"0.2 g")
    form.Subtype = pikepdf.Name.Form
    shared = pdf.make_indirect(form)
    for _ in range(2):
        pdf.add_blank_page()
        pdf.pages[-1].Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F=shared))
    source = tmp_path / "shared.pdf"
    pdf.save(source)

    with pikepdf.open(_invert(source)) as out:
        assert _last(out.pages[1].Resources.XObject.F, "g") == pytest.approx([0.8])


def test_direct_xobject_is_processed(make_pdf: PdfFactory) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pikepdf.Stream(pdf, b"0.2 g")
        form.Subtype = pikepdf.Name.Form
        other = pikepdf.Dictionary(Subtype=pikepdf.Name.PS)
        # Streams are always indirect in a saved file; dictionaries can stay direct.
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(F=form, PS=other))

    with pikepdf.open(_invert(make_pdf(b"", resources=resources))) as pdf:
        assert _last(pdf.pages[0].Resources.XObject.F, "g") == pytest.approx([0.8])
