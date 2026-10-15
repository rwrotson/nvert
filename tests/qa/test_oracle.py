from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

from nvert_qa.classify import classify_page
from nvert_qa.engines import EngineIdentity, RenderedPage, TextChar
from nvert_qa.oracle import color_tier, drift_tier, geometry_tier, identity_tier
from nvert_qa.render import RenderError, RenderPolicy, render_isolated


def _page(color: tuple[int, int, int, int]) -> RenderedPage:
    pixels = np.zeros((2, 2, 4), dtype=np.uint8)
    pixels[:] = color
    identity = EngineIdentity(
        name="test",
        version="1",
        library_sha256="abc",
        dpi=72,
        antialiasing="fixed",
        icc=True,
        annotations=True,
        forms=True,
        font_list_sha256="font",
    )
    return RenderedPage(pixels, identity, (TextChar("A", (0, 0, 1, 1)),), ())


def test_identity_and_geometry_mutants() -> None:
    original = _page((255, 0, 0, 255))
    assert identity_tier(original, original).status == "PASS"
    changed = _page((254, 0, 0, 255))
    assert identity_tier(original, changed).failing_pixels == 4
    assert geometry_tier(original, changed).status == "PASS"
    shifted = RenderedPage(changed.rgba, changed.identity, (TextChar("A", (0.5, 0, 1, 1)),), ())
    assert geometry_tier(original, shifted).status == "FAIL"
    alpha = _page((255, 0, 0, 254))
    assert geometry_tier(original, alpha).status == "FAIL"


def test_color_and_drift_mutants() -> None:
    original = _page((255, 0, 0, 255))
    inverted = _page((0, 255, 255, 255))
    assert color_tier(original, inverted, tolerance=0).status == "PASS"
    assert color_tier(original, _page((1, 255, 255, 255)), tolerance=0).status == "FAIL"
    assert drift_tier(original, inverted, original, inverted).status == "PASS"
    assert drift_tier(original, inverted, original, original).status == "FAIL"


@pytest.mark.parametrize("engine", ["pdfium", "mupdf"])
def test_isolated_noop_render(make_pdf: Callable[..., Path], engine: str) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    pdf_bytes = Path(source).read_bytes()
    first = render_isolated(pdf_bytes, engine, 0, 72)
    second = render_isolated(pdf_bytes, engine, 0, 72)
    assert first.rgba.shape[2] == 4
    assert identity_tier(first, second).status == "PASS"
    assert geometry_tier(first, second).status == "PASS"
    assert classify_page(pdf_bytes, 0).simple


def test_render_input_limit() -> None:
    with pytest.raises(RenderError, match="QA input limit"):
        render_isolated(b"too big", "pdfium", 0, 72, policy=RenderPolicy(max_input_bytes=1))
