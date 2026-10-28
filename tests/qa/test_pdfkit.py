import sys
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pikepdf
import pytest

from nvert_qa.oracle import drift_tier, geometry_tier
from nvert_qa.render import render_isolated

_RENDERER = Path(__file__).resolve().parents[2] / "qa/pdfkit/build/pdfkit-render"


@pytest.mark.skipif(
    sys.platform != "darwin" or not _RENDERER.is_file(), reason="PDFKit renderer is absent"
)
def test_pdfkit_renders_transparent_page_in_pdf_orientation(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 10 10 re f", name="pdfkit.pdf")

    page = render_isolated(source.read_bytes(), "pdfkit", 0, 72)

    assert page.identity.name == "pdfkit"
    assert page.identity.version.startswith("PDFKit ")
    assert len(page.identity.library_sha256) == 64
    assert page.rgba.shape == (792, 612, 4)
    assert tuple(page.rgba[0, 0]) == (0, 0, 0, 0)
    assert tuple(page.rgba[785, 5]) == (255, 0, 0, 255)


@pytest.mark.skipif(
    sys.platform != "darwin" or not _RENDERER.is_file(), reason="PDFKit renderer is absent"
)
def test_pdfkit_fractional_page_edge_does_not_fail_canvas_checks(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "output.pdf"
    for path, content in (
        (source, b""),
        (output, b"q 0 0 0 rg 0 0 595.2756 841.8898 re f Q"),
    ):
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(595.2756, 841.8898))
            page.obj.Contents = pdf.make_stream(content)
            pdf.save(path)

    pdfkit_before = render_isolated(source.read_bytes(), "pdfkit", 0, 72)
    pdfkit_after = render_isolated(output.read_bytes(), "pdfkit", 0, 72)
    pdfium_before = render_isolated(source.read_bytes(), "pdfium", 0, 72)
    pdfium_after = render_isolated(output.read_bytes(), "pdfium", 0, 72)

    assert geometry_tier(pdfkit_before, pdfkit_after, background_added=True).status == "PASS"
    assert drift_tier(pdfium_before, pdfium_after, pdfkit_before, pdfkit_after).status == "PASS"


@pytest.mark.skipif(
    sys.platform != "darwin" or not _RENDERER.is_file(), reason="PDFKit renderer is absent"
)
@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize(
    ("media", "crop"),
    [((0, 50, 100, 150), None), ((0, 0, 100, 100), (10, 20, 90, 80))],
)
def test_pdfkit_places_offset_and_rotated_boxes_like_pdfium(
    tmp_path: Path,
    media: tuple[int, int, int, int],
    crop: tuple[int, int, int, int] | None,
    rotate: int,
) -> None:
    left, bottom = (crop or media)[:2]
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.MediaBox = media
        if crop is not None:
            page.obj.CropBox = crop
        page.obj.Rotate = rotate
        page.obj.Contents = pdf.make_stream(
            b"0 g %d %d 100 100 re f 1 0 0 rg %d %d 7 3 re f" % (*media[:2], left, bottom)
        )
        pdf.save(tmp_path / "boxes.pdf")
    data = (tmp_path / "boxes.pdf").read_bytes()

    pdfkit = render_isolated(data, "pdfkit", 0, 72).rgba
    pdfium = render_isolated(data, "pdfium", 0, 72).rgba

    assert pdfkit.shape == pdfium.shape
    assert np.all(pdfkit[:, :, 3] == 255)
    assert np.array_equal(pdfkit[:, :, 0] > 128, pdfium[:, :, 0] > 128)
