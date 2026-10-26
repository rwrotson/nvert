import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from nvert_qa.render import render_isolated


@pytest.mark.skipif(shutil.which("pdftocairo") is None, reason="Poppler is not installed")
def test_poppler_renders_transparent_release_fixture(
    make_pdf: Callable[..., Path],
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 10 10 re f", name="poppler.pdf")

    page = render_isolated(source.read_bytes(), "poppler", 0, 72)

    assert page.identity.name == "poppler"
    assert page.identity.version.startswith("pdftocairo version ")
    assert len(page.identity.library_sha256) == 64
    assert page.rgba.shape == (792, 612, 4)
    assert page.rgba[0, 0, 3] == 0
    assert tuple(page.rgba[785, 5]) == (255, 0, 0, 255)
