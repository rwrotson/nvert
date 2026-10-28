import shutil
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from nvert_qa.render import render_isolated

_BUNDLE = (
    Path(__file__).resolve().parents[2] / "qa/pdfjs/node_modules/pdfjs-dist/legacy/build/pdf.mjs"
)


@pytest.mark.skipif(
    shutil.which("node") is None or not _BUNDLE.is_file(), reason="PDF.js QA packages are absent"
)
def test_pdfjs_renders_transparent_release_fixture(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 10 10 re f", name="pdfjs.pdf")

    page = render_isolated(source.read_bytes(), "pdfjs", 0, 72)

    assert page.identity.name == "pdfjs"
    assert page.identity.version.startswith("PDF.js ")
    assert len(page.identity.library_sha256) == 64
    assert page.rgba.shape == (792, 612, 4)
    assert page.rgba[0, 0, 3] == 0
    assert tuple(page.rgba[785, 5]) == (255, 0, 0, 255)


@pytest.mark.skipif(
    shutil.which("node") is None or not _BUNDLE.is_file(), reason="PDF.js QA packages are absent"
)
def test_pdfjs_decodes_images_that_need_webassembly(make_pdf: Callable[..., Path]) -> None:
    encoded = BytesIO()
    Image.new("L", (8, 8), 128).save(encoded, "JPEG2000")

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = pdf.make_stream(
            encoded.getvalue(),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=8,
            Height=8,
            Filter=pikepdf.Name.JPXDecode,
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))

    source = make_pdf(b"q 612 0 0 792 0 0 cm /Im0 Do Q", name="jpx.pdf", resources=resources)

    page = render_isolated(source.read_bytes(), "pdfjs", 0, 72)

    assert tuple(page.rgba[396, 306]) == (128, 128, 128, 255)
