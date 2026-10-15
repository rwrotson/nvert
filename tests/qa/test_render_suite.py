from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import numpy as np
import pikepdf
import pytest

from nvert_qa.engines import RenderedPage
from nvert_qa.oracle import color_tier, drift_tier, geometry_tier, identity_tier
from nvert_qa.render import render_isolated

type Resources = Callable[[pikepdf.Pdf], pikepdf.Dictionary]
type ImageFactory = Callable[..., pikepdf.Stream]

ENGINES = ("pdfium", "mupdf")
PAGE_WIDTH = 612
PAGE_HEIGHT = 792
RED_RECT = b"1 0 0 rg 72 72 200 100 re f\n"
CYAN_RECT = b"0 1 1 rg 72 72 200 100 re f\n"
BLACK_CANVAS = b"0 0 0 rg 0 0 612 792 re f\n"
# A circle of radius 80 at (400, 500) gives antialiased edges at every angle.
CIRCLE = (
    b"480 500 m 480 544 444 580 400 580 c 356 580 320 544 320 500 c "
    b"320 456 356 420 400 420 c 444 420 480 456 480 500 c f\n"
)
IMAGE_DRAW = b"q 100 0 0 100 300 300 cm /Im0 Do Q\n"
TEXT = b"BT /F1 24 Tf 72 700 Td (Hello) Tj ET\n"


def _helvetica(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Font=pikepdf.Dictionary(
            F1=pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
        )
    )


def _image_resources(make_image: ImageFactory, data: bytes) -> Resources:
    def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = make_image(pdf, data, width=2, height=2)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(image)))

    return build


def _form_resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    form = pikepdf.Stream(pdf, b"0 0.5 0 rg 0 0 50 50 re f\n")
    form.Type = pikepdf.Name.XObject
    form.Subtype = pikepdf.Name.Form
    form.BBox = pikepdf.Array([0, 0, 50, 50])
    return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fx=pdf.make_indirect(form)))


def _alpha_resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    state = pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, ca=0.5)
    return pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(GS0=state))


def _with_page(path: Path, **keys: object) -> bytes:
    with pikepdf.open(path) as pdf:
        page = pdf.pages[0].obj
        for key, value in keys.items():
            page[f"/{key}"] = value
        output = BytesIO()
        pdf.save(output)
        return output.getvalue()


def _with_annotation(path: Path, rect: tuple[int, int, int, int]) -> bytes:
    with pikepdf.open(path) as pdf:
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        appearance = pikepdf.Stream(pdf, f"0 0 1 rg 0 0 {width} {height} re f".encode())
        appearance.Type = pikepdf.Name.XObject
        appearance.Subtype = pikepdf.Name.Form
        appearance.BBox = pikepdf.Array([0, 0, width, height])
        annotation = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=pikepdf.Array(rect),
            F=4,
            AP=pikepdf.Dictionary(N=pdf.make_indirect(appearance)),
        )
        pdf.pages[0].obj.Annots = pdf.make_indirect(pikepdf.Array([annotation]))
        output = BytesIO()
        pdf.save(output)
        return output.getvalue()


def _render(data: bytes, engine: str, dpi: int = 72) -> RenderedPage:
    return render_isolated(data, engine, 0, dpi)


def _image_box(dpi: int) -> np.ndarray:
    scale = dpi // 72
    mask = np.zeros((PAGE_HEIGHT * scale, PAGE_WIDTH * scale), dtype=np.bool_)
    top = (PAGE_HEIGHT - 400) * scale
    mask[top : top + 100 * scale, 300 * scale : 400 * scale] = True
    return mask


@pytest.fixture
def synthetic_pages(make_pdf: Callable[..., Path], make_image: ImageFactory) -> dict[str, bytes]:
    image = _image_resources(make_image, bytes([0, 85, 170, 255]))
    return {
        "fill": make_pdf(RED_RECT, name="fill.pdf").read_bytes(),
        "stroke": make_pdf(b"0 0 1 RG 4 w 100 400 m 400 600 l S\n", name="stroke.pdf").read_bytes(),
        "curve": make_pdf(CIRCLE, name="curve.pdf").read_bytes(),
        "text": make_pdf(TEXT, name="text.pdf", resources=_helvetica).read_bytes(),
        "image": make_pdf(IMAGE_DRAW, name="image.pdf", resources=image).read_bytes(),
        "form": make_pdf(
            b"q 2 0 0 2 100 100 cm /Fx Do Q\n", name="form.pdf", resources=_form_resources
        ).read_bytes(),
        "annotation": _with_annotation(make_pdf(b"", name="annot.pdf"), (100, 100, 200, 150)),
        "rotate": _with_page(make_pdf(RED_RECT, name="rotate.pdf"), Rotate=90),
        "offset_box": _with_page(
            make_pdf(b"1 0 0 rg 172 172 200 100 re f\n", name="offset.pdf"),
            MediaBox=pikepdf.Array([100, 100, 712, 892]),
        ),
    }


@pytest.mark.parametrize("dpi", [72, 144])
def test_original_against_itself_has_no_false_positives(
    synthetic_pages: dict[str, bytes], dpi: int
) -> None:
    for name, data in synthetic_pages.items():
        renders = {
            engine: (_render(data, engine, dpi), _render(data, engine, dpi)) for engine in ENGINES
        }
        for engine, (first, second) in renders.items():
            assert identity_tier(first, second).status == "PASS", (name, engine)
            assert geometry_tier(first, second).status == "PASS", (name, engine)
        drift = drift_tier(*renders["pdfium"], *renders["mupdf"])
        assert drift.status == "PASS", name


def test_color_mutant_fails_identity(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT, name="a.pdf").read_bytes()
    mutant = make_pdf(b"0.99608 0 0 rg 72 72 200 100 re f\n", name="b.pdf").read_bytes()
    for engine in ENGINES:
        before, after = _render(original, engine), _render(mutant, engine)
        assert identity_tier(before, after).status == "FAIL", engine
        assert geometry_tier(before, after).status == "PASS", engine


def test_glyph_shift_fails_text_geometry(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(TEXT, name="a.pdf", resources=_helvetica).read_bytes()
    shifted = TEXT.replace(b"72 700 Td", b"72.5 700 Td")
    mutant = make_pdf(shifted, name="b.pdf", resources=_helvetica).read_bytes()
    for engine in ENGINES:
        result = geometry_tier(_render(original, engine), _render(mutant, engine))
        assert result.status == "FAIL", engine
        assert result.reason == "text characters or boxes differ", engine


def test_removed_path_fails_geometry(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT + b"0 0 1 rg 300 300 50 50 re f\n", name="a.pdf").read_bytes()
    mutant = make_pdf(RED_RECT, name="b.pdf").read_bytes()
    pdfium = geometry_tier(_render(original, "pdfium"), _render(mutant, "pdfium"))
    mupdf = geometry_tier(_render(original, "mupdf"), _render(mutant, "mupdf"))
    assert pdfium.status == mupdf.status == "FAIL"
    assert mupdf.reason == "vector operation boxes differ"


def test_alpha_mutant_fails_coverage(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT, name="a.pdf").read_bytes()
    mutant = make_pdf(b"/GS0 gs " + RED_RECT, name="b.pdf", resources=_alpha_resources).read_bytes()
    for engine in ENGINES:
        result = geometry_tier(_render(original, engine), _render(mutant, engine))
        assert result.status == "FAIL", engine
        assert result.failing_pixels > 0, engine


def test_moved_annotation_fails_coverage(make_pdf: Callable[..., Path]) -> None:
    original = _with_annotation(make_pdf(b"", name="a.pdf"), (100, 100, 200, 150))
    mutant = _with_annotation(make_pdf(b"", name="b.pdf"), (110, 100, 210, 150))
    for engine in ENGINES:
        assert geometry_tier(_render(original, engine), _render(mutant, engine)).status == "FAIL"


@pytest.mark.parametrize("dpi", [72, 144])
def test_handcrafted_inversion_passes_color_tier(make_pdf: Callable[..., Path], dpi: int) -> None:
    original = make_pdf(RED_RECT + CIRCLE, name="a.pdf").read_bytes()
    inverted = make_pdf(BLACK_CANVAS + CYAN_RECT + CIRCLE, name="b.pdf").read_bytes()
    for engine in ENGINES:
        before, after = _render(original, engine, dpi), _render(inverted, engine, dpi)
        assert color_tier(before, after).status == "PASS", engine
        assert geometry_tier(before, after, background_added=True).status == "PASS", engine


def test_missing_background_fails_color_tier(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT, name="a.pdf").read_bytes()
    mutant = make_pdf(CYAN_RECT, name="b.pdf").read_bytes()
    for engine in ENGINES:
        result = color_tier(_render(original, engine), _render(mutant, engine))
        assert result.status == "FAIL", engine


@pytest.mark.parametrize("dpi", [72, 144])
def test_preserved_image_and_changed_sample(
    make_pdf: Callable[..., Path], make_image: ImageFactory, dpi: int
) -> None:
    samples = bytes([0, 85, 170, 255])
    original = make_pdf(
        RED_RECT + IMAGE_DRAW, name="a.pdf", resources=_image_resources(make_image, samples)
    ).read_bytes()
    inverted = make_pdf(
        BLACK_CANVAS + CYAN_RECT + IMAGE_DRAW,
        name="b.pdf",
        resources=_image_resources(make_image, samples),
    ).read_bytes()
    mutant = make_pdf(
        BLACK_CANVAS + CYAN_RECT + IMAGE_DRAW,
        name="c.pdf",
        resources=_image_resources(make_image, bytes([1, 85, 170, 255])),
    ).read_bytes()
    preserved = _image_box(dpi)
    for engine in ENGINES:
        before = _render(original, engine, dpi)
        assert (
            color_tier(before, _render(inverted, engine, dpi), preserved=preserved).status == "PASS"
        )
        changed = _render(mutant, engine, dpi)
        assert color_tier(before, changed, preserved=preserved, tolerance=0).status == "FAIL"
        assert identity_tier(_render(inverted, engine, dpi), changed).status == "FAIL"
