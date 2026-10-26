import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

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
