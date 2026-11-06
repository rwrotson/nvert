import base64
import zlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import numpy as np
import pikepdf
import pytest
from PIL import Image, TiffImagePlugin

from nvert.services.pdf import (
    Background,
    ColorOperation,
    Invert,
    SetColor,
    TransformPolicy,
    apply_transform,
    plan_transform,
)
from nvert.services.pdf.lzw import INLINE_MAX_CLEAR_CODES, encode_lzw
from nvert_qa.corpus.run import canvas_pages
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
        pdf.pages[0].obj.Annots = pdf.make_indirect(pikepdf.Array([pdf.make_indirect(annotation)]))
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


def _mixed_form_content(
    pdf: pikepdf.Pdf, xobjects: pikepdf.Dictionary, image: pikepdf.Stream, form_mode: str
) -> bytes:
    if form_mode not in ("mixed-page-form", "mixed-owned-inherited"):
        return b""
    xobjects.Im = image
    content = b" q 100 0 0 100 150 150 cm /Im Do Q"
    if form_mode == "mixed-owned-inherited":
        xobjects.Fm2 = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        content += b" q 100 0 0 100 450 150 cm /Fm2 Do Q"
    return content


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


def _planned_inversion(
    source: bytes,
    tmp_path: Path,
    operation: ColorOperation | None = None,
    policy: TransformPolicy | None = None,
) -> bytes:
    path = tmp_path / "planned-source.pdf"
    path.write_bytes(source)
    plan = plan_transform(path, operation or Invert(), policy)
    assert not plan.rejected, plan.blockers
    output = tmp_path / "planned-output.pdf"
    output.unlink(missing_ok=True)
    assert apply_transform(path, plan, output).status == "complete"
    return output.read_bytes()


def _contents(*streams: bytes, resources: Resources | None = None) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    page.obj.Contents = pikepdf.Array([pdf.make_stream(item) for item in streams])
    if resources is not None:
        page.obj.Resources = resources(pdf)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _assert_inverted(
    original: bytes, inverted: bytes, dpi: int, preserved: np.ndarray | None = None
) -> None:
    canvas = 0 in canvas_pages(original, inverted)
    renders = {
        engine: (_render(original, engine, dpi), _render(inverted, engine, dpi))
        for engine in ENGINES
    }
    for engine, (before, after) in renders.items():
        result = color_tier(before, after, canvas=canvas, preserved=preserved)
        assert result.status == "PASS", (engine, result)
        assert geometry_tier(before, after, background_added=canvas).status == "PASS", engine
    sizes = {pair[0].rgba.shape for pair in renders.values()}
    # Engines that disagree on the page size, as with UserUnit, are not compared.
    expected_drift = "PASS" if len(sizes) == 1 else "SKIPPED"
    assert drift_tier(*renders["pdfium"], *renders["mupdf"]).status == expected_drift


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inversion_matches_the_independent_expectation(
    make_pdf: Callable[..., Path], tmp_path: Path, dpi: int
) -> None:
    gray_text = b"0.2 g BT /F1 24 Tf 72 700 Td (Hello) Tj ET\n"
    original = make_pdf(
        RED_RECT + CIRCLE + gray_text, name="mixed.pdf", resources=_helvetica
    ).read_bytes()

    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_image_recolor_matches_rendered_inversion(
    make_pdf: Callable[..., Path], make_image: ImageFactory, tmp_path: Path, dpi: int
) -> None:
    samples = bytes([0, 85, 170, 255])
    original = make_pdf(
        IMAGE_DRAW,
        name="recolor-image.pdf",
        resources=_image_resources(make_image, samples),
    ).read_bytes()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_unfiltered_image_recolor_matches_rendered_inversion(
    tmp_path: Path, dpi: int
) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    image = pdf.make_stream(bytes([0, 85, 170, 255]))
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 2
    image.BitsPerComponent = 8
    image.ColorSpace = pikepdf.Name.DeviceGray
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.obj.Contents = pdf.make_stream(IMAGE_DRAW)
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    original = output.getvalue()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_bilevel_ccitt_set_matches_independent_gray_image(tmp_path: Path, dpi: int) -> None:
    tiff = BytesIO()
    Image.new("1", (8, 1), 1).save(tiff, format="TIFF", compression="group4")
    with Image.open(BytesIO(tiff.getvalue())) as encoded_image:
        assert isinstance(encoded_image, TiffImagePlugin.TiffImageFile)
        offsets = encoded_image.tag_v2[273]
        lengths = encoded_image.tag_v2[279]
        offset = offsets[0] if isinstance(offsets, tuple) else offsets
        length = lengths[0] if isinstance(lengths, tuple) else lengths
    encoded = tiff.getvalue()[offset : offset + length]

    def document(*, compressed: bool) -> bytes:
        pdf = pikepdf.new()
        page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
        image = pdf.make_stream(encoded if compressed else bytes([128]) * 8)
        image.Type = pikepdf.Name.XObject
        image.Subtype = pikepdf.Name.Image
        image.Width, image.Height = 8, 1
        image.BitsPerComponent = 1 if compressed else 8
        image.ColorSpace = pikepdf.Name.DeviceGray
        if compressed:
            image.Filter = pikepdf.Name.CCITTFaxDecode
            image.DecodeParms = pikepdf.Dictionary(K=-1, Columns=8)
        page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
        page.obj.Contents = pdf.make_stream(IMAGE_DRAW)
        output = BytesIO()
        pdf.save(output, compress_streams=False)
        return output.getvalue()

    original = document(compressed=True)
    expected = document(compressed=False)
    revised = _planned_inversion(
        original, tmp_path, SetColor((128, 128, 128)), TransformPolicy(images="recolor")
    )
    for engine in ENGINES:
        assert (
            identity_tier(_render(revised, engine, dpi), _render(expected, engine, dpi)).status
            == "PASS"
        )


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize(
    "form_mode",
    [
        "single",
        "repeated",
        "nested",
        "shared",
        "inherited",
        "nested-inherited",
        "mixed-page-form",
        "mixed-owned-inherited",
    ],
)
def test_planned_image_in_form_matches_rendered_inversion(
    tmp_path: Path, dpi: int, form_mode: str
) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    image = pdf.make_stream(bytes((0, 85, 170, 255)))
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 2
    image.BitsPerComponent = 8
    image.ColorSpace = pikepdf.Name.DeviceGray
    form = pdf.make_stream(
        b"/Im Do",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 1, 1]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
    )
    if form_mode in ("inherited", "nested-inherited"):
        del form.Resources
    if form_mode == "nested":
        form = pdf.make_stream(
            b"/Inner Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Inner=form)),
        )
    if form_mode == "nested-inherited":
        form = pdf.make_stream(
            b"/Inner Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Inner=form, Im=image)),
        )
    xobjects = pikepdf.Dictionary(Fm=form)
    if form_mode == "inherited":
        xobjects.Im = image
    if form_mode == "shared":
        xobjects.Fm2 = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
    page.obj.Resources = pikepdf.Dictionary(XObject=xobjects)
    content = b"q 100 0 0 100 300 300 cm /Fm Do Q"
    if form_mode == "repeated":
        content += b" q 100 0 0 100 150 150 cm /Fm Do Q"
    if form_mode == "shared":
        content += b" q 100 0 0 100 150 150 cm /Fm2 Do Q"
    content += _mixed_form_content(pdf, xobjects, image, form_mode)
    page.obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    original = output.getvalue()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_packed_inline_recolor_matches_rendered_inversion(tmp_path: Path, dpi: int) -> None:
    content = b"q 100 0 0 100 300 300 cm BI /W 3 /H 2 /CS /G /BPC 2 ID \x1b\xe4 EI Q"
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize("fill", [b"", b"0.2 g ", b"0.1 0.5 0.9 rg "])
def test_planned_inline_stencil_matches_rendered_inversion(
    tmp_path: Path, dpi: int, fill: bytes
) -> None:
    content = b"q 100 0 0 100 300 300 cm " + fill + b"BI /W 3 /H 2 /IM true ID \xa5\x5f EI Q"
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_reversed_inline_decode_matches_rendered_inversion(
    tmp_path: Path, dpi: int
) -> None:
    content = (
        b"q 100 0 0 100 300 300 cm "
        b"BI /W 2 /H 2 /CS /RGB /BPC 8 /D [1 0 0 1 1 0] "
        b"ID \x00\x40\x80\xff\x20\x60\x80\xa0\xc0\x10\x50\x90 EI Q"
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize(
    ("predictor", "samples"),
    [
        (2, b"\x00\x40\x80\x7f"),
        (15, b"\x00\x00\x40\x00\x80\xff"),
    ],
)
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inline_predictor_matches_rendered_inversion(
    tmp_path: Path, predictor: int, samples: bytes, dpi: int
) -> None:
    content = (
        b"q 100 0 0 100 300 300 cm "
        b"BI /W 2 /H 2 /CS /G /BPC 8 /F /Fl /DP << /Predictor "
        + str(predictor).encode()
        + b" /Columns 2 /Colors 1 /BitsPerComponent 8 >> ID "
        + zlib.compress(samples)
        + b" EI Q"
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize("parameters", [b"null", b"[null null]"])
def test_planned_inline_null_parameters_match_rendered_inversion(
    tmp_path: Path, dpi: int, parameters: bytes
) -> None:
    wrapped = parameters.startswith(b"[")
    filters = b"[/AHx /Fl]" if wrapped else b"/Fl"
    encoded = zlib.compress(b"\x00\x40\x80\xff")
    if wrapped:
        encoded = encoded.hex().upper().encode() + b">"
    content = (
        b"q 100 0 0 100 300 300 cm BI /W 2 /H 2 /CS /G /BPC 8 /F "
        + filters
        + b" /DP "
        + parameters
        + b" ID "
        + encoded
        + b" EI Q"
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_wrapped_inline_predictor_matches_rendered_inversion(
    tmp_path: Path, dpi: int
) -> None:
    predicted = b"\x00\x00\x40\x00\x80\xff"
    encoded = zlib.compress(predicted).hex().upper().encode() + b">"
    content = (
        b"q 100 0 0 100 300 300 cm "
        b"BI /W 2 /H 2 /CS /G /BPC 8 /F [/AHx /Fl] "
        b"/DP [null << /Predictor 15 /Columns 2 /Colors 1 /BitsPerComponent 8 >>] "
        b"ID " + encoded + b" EI Q"
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_annotation_recolor_matches_rendered_inversion(
    make_pdf: Callable[..., Path], tmp_path: Path, dpi: int
) -> None:
    original = _with_annotation(make_pdf(b"", name="recolor-annotation.pdf"), (100, 100, 200, 150))

    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize(
    "streams",
    [
        (b"1 0 0 rg", b"\n72 72 200 100 re f\n"),
        (b"0.3 0.6", b" 0.9 RG 6 w 100 400 m 400 600 l S\n"),
        (b"/DeviceRGB cs 72 72 200 100 re f\n",),
        (b"72 72 200 100 re f\n0 0 m 300 300 l S\n",),
    ],
)
def test_planned_inversion_of_contents_boundaries_and_implicit_colors(
    tmp_path: Path, streams: tuple[bytes, ...]
) -> None:
    original = _contents(*streams)

    _assert_inverted(original, _planned_inversion(original, tmp_path), 72)


def test_planned_inversion_renders_like_handcrafted_expected_colors(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    original = make_pdf(RED_RECT, name="red.pdf").read_bytes()
    expected = make_pdf(BLACK_CANVAS + CYAN_RECT, name="cyan.pdf").read_bytes()
    inverted = _planned_inversion(original, tmp_path)

    for engine in ENGINES:
        assert identity_tier(_render(expected, engine), _render(inverted, engine)).status == "PASS"


def test_off_by_levels_mutants_fail_the_color_tier(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT, name="red.pdf").read_bytes()
    three_levels = make_pdf(b"0 0.988235 1 rg 72 72 200 100 re f\n", name="m3.pdf").read_bytes()
    one_level = make_pdf(b"0 0.996078 1 rg 72 72 200 100 re f\n", name="m1.pdf").read_bytes()
    for engine in ENGINES:
        before = _render(original, engine)
        assert color_tier(before, _render(three_levels, engine), canvas=False).status == "FAIL"
        result = color_tier(before, _render(one_level, engine), canvas=False, tolerance=0)
        assert result.status == "FAIL", engine


def _form_page(color: bytes) -> bytes:
    """A page color that a Form inherits for a rectangle and text."""

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"72 72 200 100 re f BT /F1 48 Tf 72 300 Td (Form) Tj ET\n",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, PAGE_WIDTH, PAGE_HEIGHT]),
        )
        result = _helvetica(pdf)
        result.XObject = pikepdf.Dictionary(Fx=form)
        return result

    return _contents(color + b" rg /Fx Do\n", resources=resources)


def _glyph_page(color: bytes) -> bytes:
    """A colored (d0) Type 3 glyph that paints a square with its own color."""

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        glyph = pdf.make_stream(b"1000 0 d0 " + color + b" rg 0 0 1000 1000 re f\n")
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            FontBBox=pikepdf.Array([0, 0, 1000, 1000]),
            FontMatrix=pikepdf.Array([0.001, 0, 0, 0.001, 0, 0]),
            CharProcs=pikepdf.Dictionary(sq=glyph),
            Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([97, pikepdf.Name.sq])),
            FirstChar=97,
            LastChar=97,
            Widths=pikepdf.Array([1000]),
            Resources=pikepdf.Dictionary(),
        )
        return pikepdf.Dictionary(Font=pikepdf.Dictionary(T3=pdf.make_indirect(font)))

    return _contents(b"BT /T3 200 Tf 72 72 Td (a) Tj ET\n", resources=resources)


@pytest.mark.parametrize("page", [_form_page, _glyph_page])
def test_planned_inversion_inside_forms_and_glyphs(
    tmp_path: Path, page: Callable[[bytes], bytes]
) -> None:
    original = page(b"1 0 0")

    _assert_inverted(original, _planned_inversion(original, tmp_path), 72)


@pytest.mark.parametrize("paint_type", [1, 2], ids=["colored", "uncolored"])
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inversion_of_tiling_patterns(tmp_path: Path, paint_type: int, dpi: int) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        cell = pdf.make_stream(
            (b"1 0 0 rg " if paint_type == 1 else b"") + b"0 0 5 5 re f",
            PatternType=1,
            PaintType=paint_type,
            TilingType=1,
            BBox=[0, 0, 10, 10],
            XStep=10,
            YStep=10,
            Resources=pikepdf.Dictionary(),
        )
        spaces = (
            pikepdf.Dictionary()
            if paint_type == 1
            else pikepdf.Dictionary(Cs=[pikepdf.Name.Pattern, pikepdf.Name.DeviceRGB])
        )
        return pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P=cell), ColorSpace=spaces)

    color = b"/Pattern cs /P scn" if paint_type == 1 else b"/Cs cs 1 0 0 /P scn"
    original = _page(color + b" 72 72 200 100 re f", resources=resources)

    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize("kind", [2, 5], ids=["axial", "lattice-mesh"])
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inversion_of_shadings(tmp_path: Path, kind: int, dpi: int) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        shading: pikepdf.Dictionary | pikepdf.Stream
        if kind == 2:
            function = pdf.make_indirect(
                pikepdf.Dictionary(
                    FunctionType=2,
                    Domain=[0, 1],
                    C0=[0.2, 0.4, 0.6],
                    C1=[0.8, 0.6, 0.4],
                    N=1,
                )
            )
            shading = pdf.make_indirect(
                pikepdf.Dictionary(
                    ShadingType=2,
                    ColorSpace=pikepdf.Name.DeviceRGB,
                    Coords=[72, 72, 272, 172],
                    Function=function,
                    Extend=[True, True],
                )
            )
        else:
            vertices = bytes(
                [
                    72,
                    72,
                    51,
                    102,
                    153,
                    172,
                    72,
                    204,
                    153,
                    102,
                    72,
                    172,
                    51,
                    102,
                    153,
                    172,
                    172,
                    204,
                    153,
                    102,
                ]
            )
            shading = pdf.make_stream(
                vertices,
                ShadingType=5,
                ColorSpace=pikepdf.Name.DeviceRGB,
                BitsPerCoordinate=8,
                BitsPerComponent=8,
                VerticesPerRow=2,
                Decode=[0, 255, 0, 255, 0, 1, 0, 1, 0, 1],
            )
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    original = _page(b"/S0 sh", resources=resources)
    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inversion_of_shading_pattern(tmp_path: Path, dpi: int) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(
                FunctionType=2,
                Domain=[0, 1],
                C0=[0.2, 0.4, 0.6],
                C1=[0.8, 0.6, 0.4],
                N=1,
            )
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[72, 72, 272, 172],
                Function=function,
            )
        )
        pattern = pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))
        return pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=pattern))

    original = _page(b"/Pattern cs /P0 scn 72 72 200 100 re f", resources=resources)
    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize("gamma", [1.0, 2.2])
def test_calgray_renderer_mismatch_is_visible_to_the_oracle(
    tmp_path: Path, dpi: int, gamma: float
) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        space = pikepdf.Array(
            [
                pikepdf.Name.CalGray,
                pikepdf.Dictionary(WhitePoint=[0.9505, 1, 1.089], Gamma=gamma),
            ]
        )
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(Cg=space))

    original = _page(b"/Cg cs 0.1 sc 72 72 200 100 re f", resources=resources)
    inverted = _planned_inversion(original, tmp_path)

    # Both local renderers use raw components, while nvert follows the declared profile.
    for engine in ENGINES:
        result = color_tier(_render(original, engine, dpi), _render(inverted, engine, dpi))
        assert result.status == "FAIL", engine
        assert result.failing_pixels > 0, engine


@pytest.mark.parametrize("page", [_form_page, _glyph_page])
def test_off_by_levels_mutants_inside_forms_and_glyphs_fail_the_color_tier(
    page: Callable[[bytes], bytes],
) -> None:
    original = page(b"1 0 0")
    three_levels = page(b"0 0.988235 1")
    for engine in ENGINES:
        before = _render(original, engine)
        assert color_tier(before, _render(three_levels, engine), canvas=False).status == "FAIL"


def test_abutting_fills_pass_the_corpus_color_tier(tmp_path: Path) -> None:
    # Two same-color cells share an edge inside one pixel column, as in table rows.
    original = _contents(
        b"1 1 1 rg 0 0 612 792 re f 0.941 g "
        b"79.798 400 105.0975 14 re f 184.8955 400 219.2 14 re f\n"
    )
    inverted = _planned_inversion(original, tmp_path)
    # The page-wide white fill is a proven explicit background, so no canvas is added.
    assert not canvas_pages(original, inverted)
    for engine in ENGINES:
        before, after = _render(original, engine), _render(inverted, engine)
        result = color_tier(before, after, canvas=False, exclude_edges=True)
        assert result.status == "PASS", engine
    # MuPDF blends the seam toward the inverted backdrop, so full-pixel comparison fails there.
    mupdf = color_tier(_render(original, "mupdf"), _render(inverted, "mupdf"), canvas=False)
    assert mupdf.status == "FAIL"


def _page(
    content: bytes, *, resources: Resources | None = None, keys: dict[str, object] | None = None
) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT)).obj
    page.Contents = pdf.make_stream(content)
    if resources is not None:
        page.Resources = resources(pdf)
    for key, value in (keys or {}).items():
        page[f"/{key}"] = value
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize(
    "keys",
    [
        {"Rotate": 90},
        {"MediaBox": pikepdf.Array([100, 100, 712, 892])},
        {"CropBox": pikepdf.Array([50, 50, 562, 742])},
        {"UserUnit": 2},
    ],
    ids=["rotate", "offset", "crop", "user-unit"],
)
def test_canvas_covers_pages_of_any_geometry(
    tmp_path: Path, keys: dict[str, object], dpi: int
) -> None:
    original = _page(RED_RECT + b"1 0 0 rg 172 172 50 50 re f\n" + CIRCLE, keys=keys)
    inverted = _planned_inversion(original, tmp_path)

    assert canvas_pages(original, inverted) == {0}
    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("background", [b"1 g 0 0 612 792 re f\n", b"0.9 g -10 -10 700 900 re f\n"])
def test_explicit_backgrounds_invert_without_a_canvas(tmp_path: Path, background: bytes) -> None:
    original = _page(background + RED_RECT + CIRCLE)
    inverted = _planned_inversion(original, tmp_path)

    assert not canvas_pages(original, inverted)
    _assert_inverted(original, inverted, 72)


def test_white_foreground_objects_invert_over_the_canvas(tmp_path: Path) -> None:
    original = _page(TEXT + b"1 g 100 100 200 200 re f\n", resources=_helvetica)
    inverted = _planned_inversion(original, tmp_path)

    assert canvas_pages(original, inverted) == {0}
    _assert_inverted(original, inverted, 72)


def test_opaque_white_scan_stays_white_over_a_hidden_canvas(
    tmp_path: Path, make_image: ImageFactory
) -> None:
    scan = _image_resources(make_image, bytes([255, 255, 255, 255]))
    original = _page(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n" + RED_RECT, resources=scan)
    inverted = _planned_inversion(original, tmp_path)

    assert canvas_pages(original, inverted) == {0}
    preserved = np.ones((PAGE_HEIGHT, PAGE_WIDTH), dtype=np.bool_)
    preserved[PAGE_HEIGHT - 172 : PAGE_HEIGHT - 72, 72:272] = False
    _assert_inverted(original, inverted, 72, preserved)
    for engine in ENGINES:
        after = _render(inverted, engine).rgba
        assert np.all(after[0:10, 0:10, :3] == 255), engine


def test_background_operation_paints_the_canvas_color(tmp_path: Path) -> None:
    original = _page(RED_RECT)
    gray = _planned_inversion(original, tmp_path, Background((242, 242, 242)))

    assert canvas_pages(original, gray) == {0}
    for engine in ENGINES:
        before, after = _render(original, engine), _render(gray, engine)
        uncovered = before.rgba[:, :, 3] == 0
        assert np.all(after.rgba[uncovered][:, :3] == 242), engine
        assert np.all(after.rgba[:, :, 3] == 255), engine
        opaque = before.rgba[:, :, 3] == 255
        assert np.array_equal(after.rgba[opaque], before.rgba[opaque]), engine


def test_canvas_mutants_fail_color_and_coverage(make_pdf: Callable[..., Path]) -> None:
    original = make_pdf(RED_RECT, name="a.pdf").read_bytes()
    three_levels = make_pdf(b"0.011765 g 0 0 612 792 re f\n" + CYAN_RECT, name="b.pdf").read_bytes()
    strip = make_pdf(b"0 0 0 rg 0 0 612 772 re f\n" + CYAN_RECT, name="c.pdf").read_bytes()
    for engine in ENGINES:
        before = _render(original, engine)
        assert color_tier(before, _render(three_levels, engine)).status == "FAIL", engine
        result = geometry_tier(before, _render(strip, engine), background_added=True)
        assert result.status == "FAIL", engine
        assert result.reason == "background does not cover page", engine


@pytest.mark.parametrize("dpi", [72, 144])
def test_canvas_on_a_page_with_fractional_pixel_edges(tmp_path: Path, dpi: int) -> None:
    # A4 is 595.28 by 841.89 pt, so the last pixel row and column lie partly off the page.
    original = _page(RED_RECT + CIRCLE, keys={"MediaBox": pikepdf.Array([0, 0, 595.28, 841.89])})
    inverted = _planned_inversion(original, tmp_path)

    assert canvas_pages(original, inverted) == {0}
    _assert_inverted(original, inverted, dpi)


def _configure_jpeg_variant(pdf: pikepdf.Pdf, image: pikepdf.Stream, name: str) -> None:
    if name in (
        "rgb-jpeg-a85",
        "rgb-jpeg-ahx",
        "rgb-jpeg-rl",
        "gray-jpeg-a85",
        "gray-jpeg-ahx",
        "gray-jpeg-rl",
    ):
        raw = image.read_raw_bytes()
        outer = pikepdf.Name.ASCII85Decode if name.endswith("a85") else pikepdf.Name.ASCIIHexDecode
        wrapped = (
            base64.a85encode(raw) + b"~>"
            if name.endswith("a85")
            else raw.hex().encode("ascii") + b">"
            if name.endswith("ahx")
            else _run_length_literal(raw)
        )
        if name.endswith("rl"):
            outer = pikepdf.Name.RunLengthDecode
        image.write(wrapped, filter=pikepdf.Array([outer, pikepdf.Name.DCTDecode]))
    if name == "rgb-jpeg-ct0":
        image.DecodeParms = pikepdf.Dictionary(ColorTransform=0)
    elif name.endswith("empty-dp"):
        image.DecodeParms = pikepdf.Dictionary()
    _configure_jpeg_mask(pdf, image, name)


def _configure_jpeg_mask(pdf: pikepdf.Pdf, image: pikepdf.Stream, name: str) -> None:
    if name == "rgb-jpeg-color-key":
        image.Mask = pikepdf.Array([0, 20, 0, 50, 0, 90])
    if name == "rgb-jpeg-explicit-mask":
        image.Mask = pdf.make_stream(
            b"\x80\x40",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=2,
            Height=2,
            ImageMask=True,
        )
    if name in (
        "rgb-jpeg-opaque-mask",
        "rgb-jpeg-opaque-mask-1",
        "rgb-jpeg-opaque-mask-16",
        "rgb-jpeg-opaque-matte",
    ):
        bits = 1 if name.endswith("-1") else 16 if name.endswith("-16") else 8
        alpha = b"\xc0\xc0" if bits == 1 else b"\xff" * 8 if bits == 16 else b"\xff" * 4
        image.SMask = pdf.make_stream(
            zlib.compress(alpha),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=2,
            Height=2,
            BitsPerComponent=bits,
            ColorSpace=pikepdf.Name.DeviceGray,
            Filter=pikepdf.Name.FlateDecode,
        )
        if name == "rgb-jpeg-opaque-matte":
            image.SMask.Matte = pikepdf.Array([0.9, 0.2, 0.1])


def _configure_color_key(image: pikepdf.Stream, name: str) -> None:
    if name == "color-key-shift":
        image.Mask = pikepdf.Array([0, 0])
    else:
        # 120 and its inverse 135 stay transparent; 0, 200, and 255 stay opaque.
        image.Mask = pikepdf.Array([100, 155])


def _run_length_literal(data: bytes) -> bytes:
    return (
        b"".join(
            bytes((len(chunk) - 1,)) + chunk
            for chunk in (data[index : index + 128] for index in range(0, len(data), 128))
        )
        + b"\x80"
    )


def _image_variant(name: str) -> bytes:
    """Build a 2x2 page image that exercises one qualified Stage 6 image feature."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    image = pdf.make_stream(
        zlib.compress(bytes([0, 120, 200, 255])),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=2,
        Height=2,
        BitsPerComponent=8,
        ColorSpace=pikepdf.Name.DeviceGray,
        Filter=pikepdf.Name.FlateDecode,
    )
    if name in ("soft-mask", "packed-soft-mask", "sixteen-bit-soft-mask"):
        image.write(
            zlib.compress(bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 90, 90, 90])),
            filter=pikepdf.Name.FlateDecode,
        )
        image.ColorSpace = pikepdf.Name.DeviceRGB
        alpha = (
            b"\xe0\x40"
            if name == "packed-soft-mask"
            else b"\xff\xff\x80\x00\x40\x00\x00\x00"
            if name == "sixteen-bit-soft-mask"
            else bytes([255, 128, 64, 0])
        )
        image.SMask = pdf.make_stream(
            zlib.compress(alpha),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=2,
            Height=2,
            BitsPerComponent=2
            if name == "packed-soft-mask"
            else 16
            if name == "sixteen-bit-soft-mask"
            else 8,
            ColorSpace=pikepdf.Name.DeviceGray,
            Filter=pikepdf.Name.FlateDecode,
        )
    elif name in ("color-key", "color-key-shift"):
        _configure_color_key(image, name)
    elif name == "explicit-mask":
        image.Mask = pdf.make_stream(
            b"\x80\x40",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=2,
            Height=2,
            ImageMask=True,
        )
    elif name in (
        "gray-jpeg",
        "gray-jpeg-empty-dp",
        "gray-jpeg-a85",
        "gray-jpeg-ahx",
        "gray-jpeg-rl",
    ):
        encoded = BytesIO()
        Image.frombytes("L", (2, 2), bytes((0, 85, 170, 255))).save(
            encoded, format="JPEG", quality=100
        )
        image.write(encoded.getvalue(), filter=pikepdf.Name.DCTDecode)
        _configure_jpeg_variant(pdf, image, name)
    elif name in (
        "rgb-jpeg",
        "rgb-jpeg-ct0",
        "rgb-jpeg-empty-dp",
        "rgb-jpeg-a85",
        "rgb-jpeg-ahx",
        "rgb-jpeg-rl",
        "rgb-jpeg-color-key",
        "rgb-jpeg-explicit-mask",
        "rgb-jpeg-opaque-mask",
        "rgb-jpeg-opaque-mask-1",
        "rgb-jpeg-opaque-mask-16",
        "rgb-jpeg-opaque-matte",
    ):
        encoded = BytesIO()
        Image.frombytes(
            "RGB", (2, 2), bytes((0, 40, 80, 120, 160, 200, 255, 30, 60, 90, 130, 170))
        ).save(encoded, format="JPEG", quality=100)
        image.ColorSpace = pikepdf.Name.DeviceRGB
        image.write(encoded.getvalue(), filter=pikepdf.Name.DCTDecode)
        _configure_jpeg_variant(pdf, image, name)
    elif name == "reversed-decode":
        image.Decode = pikepdf.Array([1, 0])
    else:
        palette = bytes([0, 0, 0, 255, 255, 255, 255, 0, 0, 0, 255, 255])
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 3, pikepdf.String(palette)]
        )
        image.write(zlib.compress(bytes([0, 1, 2, 3])), filter=pikepdf.Name.FlateDecode)
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.obj.Contents = pdf.make_stream(b"0.5 g 0 0 612 792 re f " + IMAGE_DRAW)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "variant",
    [
        "soft-mask",
        "packed-soft-mask",
        "sixteen-bit-soft-mask",
        "color-key",
        "color-key-shift",
        "explicit-mask",
        "gray-jpeg",
        "gray-jpeg-empty-dp",
        "gray-jpeg-a85",
        "gray-jpeg-ahx",
        "gray-jpeg-rl",
        "rgb-jpeg",
        "rgb-jpeg-ct0",
        "rgb-jpeg-empty-dp",
        "rgb-jpeg-a85",
        "rgb-jpeg-ahx",
        "rgb-jpeg-rl",
        "rgb-jpeg-color-key",
        "rgb-jpeg-explicit-mask",
        "rgb-jpeg-opaque-mask",
        "rgb-jpeg-opaque-mask-1",
        "rgb-jpeg-opaque-mask-16",
        "rgb-jpeg-opaque-matte",
        "reversed-decode",
        "indexed",
    ],
)
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_image_feature_recolor_matches_rendered_inversion(
    tmp_path: Path, variant: str, dpi: int
) -> None:
    original = _image_variant(variant)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_image_identity_predictor_with_dimensions_matches_rendered_inversion(
    tmp_path: Path, dpi: int
) -> None:
    with pikepdf.open(BytesIO(_image_variant("reversed-decode"))) as pdf:
        pdf.pages[0].Resources.XObject.Im0.DecodeParms = pikepdf.Dictionary(
            Predictor=1, Columns=2, Colors=1, BitsPerComponent=8
        )
        output = BytesIO()
        pdf.save(output)
    original = output.getvalue()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize(
    ("bits", "samples"),
    [(1, b"\x7f\xbf"), (2, b"\x3f\x6f"), (4, b"\x0f\x5a")],
)
def test_packed_gray_color_key_shift_matches_rendered_inversion(
    tmp_path: Path, dpi: int, bits: int, samples: bytes
) -> None:
    with pikepdf.open(BytesIO(_image_variant("color-key"))) as pdf:
        image = pdf.pages[0].Resources.XObject.Im0
        image.BitsPerComponent = bits
        image.Mask = pikepdf.Array([0, 0])
        image.write(zlib.compress(samples), filter=pikepdf.Name.FlateDecode)
        output = BytesIO()
        pdf.save(output)
    original = output.getvalue()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize(
    ("bits", "alpha"),
    [
        (1, b"\xc0\xc0"),
        (2, b"\xf0\xf0"),
        (4, b"\xff\xff"),
        (8, b"\xff" * 4),
        (16, b"\xff" * 8),
    ],
)
def test_planned_opaque_matte_image_matches_rendered_inversion(
    tmp_path: Path, dpi: int, bits: int, alpha: bytes
) -> None:
    with pikepdf.open(BytesIO(_image_variant("soft-mask"))) as pdf:
        mask = pdf.pages[0].Resources.XObject.Im0.SMask
        mask.BitsPerComponent = bits
        mask.write(zlib.compress(alpha), filter=pikepdf.Name.FlateDecode)
        mask.Matte = pikepdf.Array([0.9, 0.2, 0.1])
        output = BytesIO()
        pdf.save(output)
    original = output.getvalue()

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize("variant", ["rgb-jpeg", "rgb-jpeg-ct0"])
def test_rgb_jpeg_constant_decode_matches_rendered_target(
    tmp_path: Path, dpi: int, variant: str
) -> None:
    original = _image_variant(variant)
    target = (51, 102, 204)
    updated = _planned_inversion(
        original, tmp_path, SetColor(target), TransformPolicy(images="recolor")
    )

    for engine in ENGINES:
        frame = _render(updated, engine, dpi)
        scale = dpi / 72
        x = int(325 * scale)
        y = int((PAGE_HEIGHT - 325) * scale)
        actual = frame.rgba[y, x, :3]
        assert all(
            abs(int(value) - expected) <= 1 for value, expected in zip(actual, target, strict=True)
        )


@pytest.mark.parametrize(
    ("filters", "data"),
    [
        (b"/Fl", zlib.compress(bytes([0, 64, 128, 255, 10, 20, 30, 40, 50, 60, 70, 80]))),
        (
            b"/LZW",
            encode_lzw(
                bytes([0, 64, 128, 255, 10, 20, 30, 40, 50, 60, 70, 80]),
                max_clear_codes=INLINE_MAX_CLEAR_CODES,
            ),
        ),
        (b"[/AHx /Fl]", zlib.compress(bytes(range(0, 240, 20))).hex().encode() + b">"),
    ],
    ids=["flate", "lzw", "hex-flate"],
)
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_filtered_inline_recolor_matches_rendered_inversion(
    tmp_path: Path, filters: bytes, data: bytes, dpi: int
) -> None:
    content = b"q 100 0 0 100 300 300 cm BI /W 2 /H 2 /CS /RGB /BPC 8 /F %s ID %s EI Q" % (
        filters,
        data,
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_inline_identity_predictor_with_dimensions_matches_rendered_inversion(
    tmp_path: Path, dpi: int
) -> None:
    samples = bytes([0, 64, 128, 255, 10, 20, 30, 40, 50, 60, 70, 80])
    content = (
        b"q 100 0 0 100 300 300 cm BI /W 2 /H 2 /CS /RGB /BPC 8 /F /Fl "
        b"/DP << /Predictor 1 /Columns 2 /Colors 3 /BitsPerComponent 8 >> ID "
        + zlib.compress(samples)
        + b" EI Q"
    )
    original = _contents(content)

    inverted = _planned_inversion(original, tmp_path, policy=TransformPolicy(images="recolor"))

    _assert_inverted(original, inverted, dpi)


def _widget_page(field_type: str) -> bytes:
    """Build a field widget without an appearance stream, so each viewer draws it."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            Rect=pikepdf.Array([100, 600, 300, 640]),
            F=4,
            T=field_type,
            MK=pikepdf.Dictionary(BG=pikepdf.Array([0.9, 0.8, 0.2]), BC=pikepdf.Array([0.2])),
        )
    )
    if field_type == "text":
        widget.FT = pikepdf.Name.Tx
        widget.V = pikepdf.String("Ada")
        widget.DA = pikepdf.String("/Helv 18 Tf 0.1 0.3 0.7 rg")
    else:
        widget.FT = pikepdf.Name.Btn
        widget.Ff = 0
        # A checked box is blocked: viewers draw its mark in their default color.
        widget.V = widget.AS = pikepdf.Name.Off
    page.obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(
        Fields=pikepdf.Array([widget]),
        DR=pikepdf.Dictionary(
            Font=pikepdf.Dictionary(
                Helv=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
        ),
    )
    page.obj.Contents = pdf.make_stream(b"0.5 g 0 0 612 792 re f")
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize("dpi", [72, 144])
@pytest.mark.parametrize("stateful", [False, True])
def test_planned_static_widget_appearance_matches_rendered_inversion(
    tmp_path: Path, dpi: int, stateful: bool
) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(PAGE_WIDTH, PAGE_HEIGHT))
    appearance = pdf.make_stream(
        b"0.2 g 0 0 200 40 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 200, 40]),
    )
    normal = (
        pikepdf.Dictionary(
            Off=pdf.make_stream(
                b"0.1 g 0 0 200 40 re f",
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Form,
                BBox=pikepdf.Array([0, 0, 200, 40]),
            ),
            On=appearance,
        )
        if stateful
        else appearance
    )
    widget = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Widget,
            FT=pikepdf.Name.Btn,
            Rect=pikepdf.Array([100, 600, 300, 640]),
            F=4,
            AP=pikepdf.Dictionary(N=normal),
        )
    )
    if stateful:
        widget.V = widget.AS = pikepdf.Name.On
    page.obj.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    page.obj.Contents = pdf.make_stream(b"0.5 g 0 0 612 792 re f")
    output = BytesIO()
    pdf.save(output)
    original = output.getvalue()

    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)


@pytest.mark.parametrize("field_type", ["text", "checkbox-off"])
@pytest.mark.parametrize("dpi", [72, 144])
def test_planned_widget_recolor_matches_viewer_drawn_appearance(
    tmp_path: Path, field_type: str, dpi: int
) -> None:
    original = _widget_page(field_type)

    _assert_inverted(original, _planned_inversion(original, tmp_path), dpi)
