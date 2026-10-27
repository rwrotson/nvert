import sys
from collections.abc import Callable
from pathlib import Path

import pytest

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
