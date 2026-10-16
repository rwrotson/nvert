import signal
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import numpy as np
import pikepdf
import pytest

from nvert_qa.classify import classify_page
from nvert_qa.engines import EngineIdentity, RenderedPage, TextChar, unpremultiply
from nvert_qa.oracle import (
    color_tier,
    drift_tier,
    geometry_tier,
    identity_tier,
    inverted_expectation,
)
from nvert_qa.render import RenderError, RenderPolicy, _exit_error, fitting_dpi, render_isolated
from nvert_qa.tolerances import tolerances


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


def test_fitting_dpi_lowers_only_when_needed() -> None:
    assert fitting_dpi(612, 792, 144, 50_000_000) == 144
    reduced = fitting_dpi(14_400, 14_400, 72, 1_000_000)
    assert reduced < 72
    assert (14_400 * reduced / 72 + 2) ** 2 <= 1_000_000
    with pytest.raises(RenderError, match="1 DPI"):
        fitting_dpi(14_400, 14_400, 72, 10)


@pytest.mark.parametrize("engine", ["pdfium", "mupdf"])
def test_large_page_renders_at_reduced_dpi(tmp_path: Path, engine: str) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(14_400, 14_400))
    path = tmp_path / "large.pdf"
    pdf.save(path)
    rendered = render_isolated(
        path.read_bytes(), engine, 0, 72, policy=RenderPolicy(max_pixels=1_000_000)
    )
    assert rendered.requested_dpi == 72
    assert rendered.identity.dpi < 72
    assert rendered.rgba.shape[0] * rendered.rgba.shape[1] <= 1_000_000


def test_worker_refusal_code_is_reported(make_pdf: Callable[..., Path]) -> None:
    pdf_bytes = make_pdf(b"").read_bytes()
    with pytest.raises(RenderError) as error:
        render_isolated(pdf_bytes, "pdfium", 0, 72, policy=RenderPolicy(max_pixels=1))
    assert error.value.code == "PIXEL_LIMIT"


def test_worker_memory_limit(make_pdf: Callable[..., Path]) -> None:
    pdf_bytes = make_pdf(b"").read_bytes()
    with pytest.raises(RenderError) as error:
        render_isolated(
            pdf_bytes, "mupdf", 0, 72, policy=RenderPolicy(max_memory_bytes=16 * 1024 * 1024)
        )
    # Linux enforces RLIMIT_DATA inside the worker, which may fail before reporting a peak.
    allowed = {"RESOURCE_LIMIT"} if sys.platform == "darwin" else {"RESOURCE_LIMIT", "CRASH"}
    assert error.value.code in allowed


def test_worker_time_limits(make_pdf: Callable[..., Path]) -> None:
    pdf_bytes = make_pdf(b"").read_bytes()
    with pytest.raises(RenderError) as error:
        render_isolated(pdf_bytes, "pdfium", 0, 72, policy=RenderPolicy(timeout_seconds=0))
    assert error.value.code == "TIMEOUT"
    assert _exit_error(-signal.SIGXCPU, "").code == "TIMEOUT"
    crashed = _exit_error(-signal.SIGKILL, "")
    assert crashed.code == "CRASH"
    assert f"exited with {-signal.SIGKILL}" in str(crashed)


def test_tolerances_have_rationale() -> None:
    values = tolerances()
    assert values.t1_box_pt == 0.01
    assert values.t2_channel == values.t3_channel == 2


def test_color_tier_keeps_preserved_regions() -> None:
    pixels = np.zeros((2, 2, 4), dtype=np.uint8)
    pixels[:] = (255, 0, 0, 255)
    pixels[0, 0] = (10, 20, 30, 255)
    original = RenderedPage(pixels, _page((0, 0, 0, 0)).identity, (), ())
    inverted = pixels.copy()
    inverted[:, :, :3] = 255 - pixels[:, :, :3]
    inverted[0, 0] = (10, 20, 30, 255)
    output = RenderedPage(inverted, original.identity, (), ())
    preserved = np.zeros((2, 2), dtype=np.bool_)
    preserved[0, 0] = True
    assert color_tier(original, output, tolerance=0).status == "FAIL"
    assert color_tier(original, output, preserved=preserved, tolerance=0).status == "PASS"
    with pytest.raises(ValueError, match="preserved mask"):
        color_tier(original, output, preserved=np.zeros((1, 1), dtype=np.bool_))


def test_color_tier_ignores_edges_for_non_affine_maps() -> None:
    pixels = np.zeros((8, 8, 4), dtype=np.uint8)
    pixels[:, :4] = (255, 0, 0, 255)
    original = RenderedPage(pixels, _page((0, 0, 0, 0)).identity, (), ())
    expected = inverted_expectation(original)
    actual = np.dstack([expected, np.full((8, 8), 255, dtype=np.uint8)])
    actual[:, 3:5, :3] = 128
    output = RenderedPage(actual, original.identity, (), ())
    assert color_tier(original, output).status == "FAIL"
    assert color_tier(original, output, affine=False).status == "PASS"
    actual[0, 0, :3] = 0
    assert color_tier(original, output, affine=False).status == "FAIL"


def test_canvas_inversion_identity_on_antialiased_edge() -> None:
    edge = _page((200, 0, 0, 128))
    expected = inverted_expectation(edge)
    composited = np.rint(128 / 255 * 200 + (1 - 128 / 255) * 255)
    assert int(expected[0, 0, 0]) == 255 - int(composited)


def test_unpremultiply_restores_straight_alpha() -> None:
    pixels = np.array([[[9, 0, 0, 9], [0, 0, 0, 0], [128, 64, 0, 128]]], dtype=np.uint8)
    assert unpremultiply(pixels).tolist() == [[[255, 0, 0, 9], [0, 0, 0, 0], [255, 128, 0, 128]]]


def test_classifier_marks_malformed_resources_ineligible() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pikepdf.String("x")))
    stream = BytesIO()
    pdf.save(stream)

    page_class = classify_page(stream.getvalue(), 0)

    assert not page_class.simple
    assert page_class.reasons == ("invalid_resources",)
