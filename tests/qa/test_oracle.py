import json
import os
import select
import signal
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import IO

import numpy as np
import pikepdf
import pytest

from nvert_qa import render
from nvert_qa.classify import classify_page
from nvert_qa.engines import EngineIdentity, RenderedPage, TextChar, unpremultiply
from nvert_qa.oracle import (
    color_tier,
    drift_tier,
    geometry_tier,
    identity_tier,
    inverted_expectation,
    on_page,
)
from nvert_qa.render import (
    RenderError,
    RenderPolicy,
    _exit_error,
    _load_result,
    _save_page,
    fitting_dpi,
    render_batch,
    render_isolated,
)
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


def test_drift_skips_engines_that_size_the_original_differently() -> None:
    small = _page((255, 0, 0, 255))
    large = RenderedPage(np.zeros((4, 4, 4), dtype=np.uint8), small.identity, (), ())

    skipped = drift_tier(small, small, large, large)
    assert (skipped.status, skipped.reason) == (
        "SKIPPED",
        "engines disagree on original dimensions",
    )
    assert drift_tier(small, large, large, large).status == "FAIL"
    assert drift_tier(small, small, large, small).status == "FAIL"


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


def test_split_text_log_entries_keep_geometry_but_path_boxes_do_not() -> None:
    page = _page((255, 0, 0, 255))
    grouped = (("fill-path", (0.0, 0.0, 5.0, 5.0)), ("fill-text", (1.0, 1.0, 9.0, 3.0)))
    split = (
        ("fill-path", (0.0, 0.0, 5.0, 5.0)),
        ("fill-text", (1.0, 1.0, 1.0, 1.0)),
        ("fill-text", (9.0, 3.0, 9.0, 3.0)),
    )
    moved = (("fill-path", (0.0, 0.0, 5.0, 6.0)), ("fill-text", (1.0, 1.0, 9.0, 3.0)))

    def boxes(value: tuple[tuple[str, tuple[float, float, float, float]], ...]) -> RenderedPage:
        return RenderedPage(page.rgba, page.identity, page.text, value)

    assert geometry_tier(boxes(grouped), boxes(split)).status == "PASS"
    assert geometry_tier(boxes(grouped), boxes(moved)).status == "FAIL"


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


def test_worker_results_are_whole_archives_or_protocol_errors(tmp_path: Path) -> None:
    result = tmp_path / "0.npz"
    _save_page(result, _page((1, 2, 3, 255)))
    assert [path.name for path in tmp_path.iterdir()] == ["0.npz"]
    assert _load_result(result, RenderPolicy()).rgba[0, 0].tolist() == [1, 2, 3, 255]

    # A worker killed mid-write would leave a truncated archive.
    result.write_bytes(result.read_bytes()[:100])
    with pytest.raises(RenderError) as error:
        _load_result(result, RenderPolicy())
    assert error.value.code == "WORKER_PROTOCOL"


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
    assert color_tier(original, output, exclude_edges=True).status == "PASS"
    actual[0, 0, :3] = 0
    assert color_tier(original, output, exclude_edges=True).status == "FAIL"


def test_color_tier_ignores_seams_that_appear_only_in_the_output() -> None:
    pixels = np.full((8, 8, 4), 255, dtype=np.uint8)
    pixels[..., :3] = 239
    original = RenderedPage(pixels, _page((0, 0, 0, 0)).identity, (), ())
    expected = inverted_expectation(original)
    actual = np.dstack([expected, np.full((8, 8), 255, dtype=np.uint8)])
    actual[:, 4, :3] = 13
    output = RenderedPage(actual, original.identity, (), ())
    assert color_tier(original, output).status == "FAIL"
    assert color_tier(original, output, exclude_edges=True).status == "PASS"
    # A wrong color is not a seam, even though it creates an output edge of its own.
    actual[:, 4, :3] = 40
    assert color_tier(original, output, exclude_edges=True).status == "FAIL"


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


def test_classifier_walks_forms_deeper_than_the_recursion_limit() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    innermost = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Subtype=pikepdf.Name.Type3))
    )
    resources = innermost
    for _ in range(sys.getrecursionlimit() + 100):
        form = pdf.make_stream(b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        form.Resources = resources
        # A sibling form without resources inherits the enclosing dictionary.
        inherited = pdf.make_stream(b"", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm0=form, Fm1=inherited))
    page.obj.Resources = resources
    stream = BytesIO()
    pdf.save(stream)

    assert classify_page(stream.getvalue(), 0).reasons == ("type3",)


@pytest.mark.parametrize("inline", [False, True])
def test_classifier_observes_images_inside_type3_glyphs(inline: bool) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    image = pdf.make_stream(
        b"\x00\x00\x00",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
    )
    drawing = b"BI /W 1 /H 1 /CS /RGB /BPC 8 ID \x00\x00\x00 EI" if inline else b"/Im0 Do"
    # Only the drawn image may make the page an observed one.
    xobjects = pikepdf.Dictionary() if inline else pikepdf.Dictionary(Im0=image)
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type3,
            CharProcs=pikepdf.Dictionary(a=pdf.make_stream(b"1 0 d0 " + drawing)),
            Resources=pikepdf.Dictionary(XObject=xobjects),
        )
    )
    page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font, F2=font))
    stream = BytesIO()
    pdf.save(stream)

    assert classify_page(stream.getvalue(), 0).reasons == ("image_observe", "type3")


def test_batch_renders_pages_and_dpis_in_one_worker(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    requests = [(0, 72), (0, 144)]

    results = render_batch(source, "pdfium", requests)

    assert all(isinstance(item, RenderedPage) for item in results)
    for (page, dpi), item in zip(requests, results, strict=True):
        assert isinstance(item, RenderedPage)
        single = render_isolated(source.read_bytes(), "pdfium", page, dpi)
        assert np.array_equal(item.rgba, single.rgba)


def test_batch_reports_a_failing_page_and_continues(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"")

    first, missing, last = render_batch(source, "mupdf", [(0, 72), (5, 72), (0, 72)])

    assert isinstance(first, RenderedPage)
    assert isinstance(last, RenderedPage)
    assert isinstance(missing, RenderError)
    assert missing.code == "CRASH"
    assert "raised" in str(missing)


@pytest.mark.parametrize(
    ("failure_code", "message"),
    [("RESOURCE_LIMIT", "exceeded memory limit"), ("CRASH", "exited with 1")],
)
def test_batch_reports_final_worker_failure_with_complete_archives(
    make_pdf: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    failure_code: str,
    message: str,
) -> None:
    source = make_pdf(b"")

    def fail_after_rendering(
        process: subprocess.Popen[bytes], folder: Path, policy: RenderPolicy
    ) -> int:
        assert process.wait(timeout=10) == 0
        assert sorted(path.name for path in folder.glob("*.npz")) == ["0.npz", "1.npz"]
        if failure_code == "RESOURCE_LIMIT":
            raise RenderError(failure_code, "render worker exceeded memory limit")
        return 1

    monkeypatch.setattr(render, "_wait", fail_after_rendering)

    with pytest.raises(RenderError, match=message) as error:
        render_batch(source, "pdfium", [(0, 72), (0, 144)])
    assert error.value.code == failure_code


def test_batch_restarts_after_the_failed_request(
    make_pdf: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"")
    requests = [(0, 72), (0, 90), (0, 108), (0, 144)]
    calls: list[list[list[int]]] = []

    def wait_with_partial_results(
        process: subprocess.Popen[bytes], folder: Path, policy: RenderPolicy
    ) -> int:
        calls.append(json.loads((folder / "requests.json").read_text()))
        assert process.wait(timeout=10) == 0
        if len(calls) == 1:
            for index in range(1, len(requests)):
                (folder / f"{index}.npz").unlink()
            return -signal.SIGKILL
        return 0

    monkeypatch.setattr(render, "_wait", wait_with_partial_results)

    results = render_batch(source, "pdfium", requests)

    assert calls == [[[0, 72], [0, 90], [0, 108], [0, 144]], [[0, 108], [0, 144]]]
    first, failed, third, fourth = results
    assert isinstance(failed, RenderError)
    assert failed.code == "CRASH"
    assert f"exited with {-signal.SIGKILL}" in str(failed)
    for result, dpi in ((first, 72), (third, 108), (fourth, 144)):
        assert isinstance(result, RenderedPage)
        assert result.identity.dpi == dpi


@pytest.fixture
def renderer_helper(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Path]]:
    process: subprocess.Popen[bytes] | None = None
    helper_pid: int | None = None
    helper_dirs: list[Path] = []
    helper_script = (
        "import os, tempfile, time\n"
        "print(os.getpid(), tempfile.gettempdir(), flush=True)\n"
        "time.sleep(60)\n"
    )
    worker_script = (
        "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', sys.argv[1]]).wait()\n"
    )

    def launch(
        command: list[str],
        *,
        stderr: IO[bytes],
        env: dict[str, str],
        start_new_session: bool = False,
        **streams: int,
    ) -> subprocess.Popen[bytes]:
        nonlocal process, helper_pid
        process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test scripts
            [command[0], "-c", worker_script, helper_script],
            stdin=streams["stdin"],
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=env,
            start_new_session=start_new_session,
        )
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 5)[0]
        pid, directory = process.stdout.readline().decode().rstrip("\n").split(" ", 1)
        helper_pid = int(pid)
        helper_dirs.append(Path(directory))
        return process

    monkeypatch.setattr(
        render, "subprocess", SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL)
    )
    try:
        yield helper_dirs
    finally:
        if process is not None:
            assert process.stdout is not None
            with process.stdout:
                if helper_pid is not None and not select.select([process.stdout], [], [], 0)[0]:
                    with suppress(ProcessLookupError):
                        os.kill(helper_pid, signal.SIGKILL)
            if process.returncode is None:
                process.kill()
                subprocess.Popen.wait(process, timeout=10)


@pytest.mark.parametrize("failure", ["timeout", "cancel", "exit"])
def test_failed_batch_terminates_helper_and_reaps_worker(
    make_pdf: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    renderer_helper: list[Path],
    failure: str,
) -> None:
    source = make_pdf(b"")
    workers: list[tuple[subprocess.Popen[bytes], Path]] = []
    worker_wait = render._wait

    def wait_with_helper(
        process: subprocess.Popen[bytes], folder: Path, policy: RenderPolicy
    ) -> int:
        workers.append((process, folder))
        wait = process.wait

        def wait_before_cleanup() -> int:
            assert folder.is_dir()
            return wait(timeout=10)

        monkeypatch.setattr(process, "wait", wait_before_cleanup)
        if failure == "cancel":
            raise KeyboardInterrupt
        if failure == "exit":
            process.kill()
        return worker_wait(process, folder, policy)

    monkeypatch.setattr(render, "_wait", wait_with_helper)

    policy = RenderPolicy(timeout_seconds=0 if failure == "timeout" else 10)
    if failure == "cancel":
        with pytest.raises(KeyboardInterrupt):
            render_batch(source, "pdfium", [(0, 72)], policy=policy)
    else:
        (result,) = render_batch(source, "pdfium", [(0, 72)], policy=policy)
        assert isinstance(result, RenderError)
        assert result.code == ("TIMEOUT" if failure == "timeout" else "CRASH")

    ((process, folder),) = workers
    # EOF proves the helper closed its inherited write end after the worker was reaped.
    assert process.returncode is not None
    assert process.stdout is not None
    assert select.select([process.stdout], [], [], 2)[0]
    assert process.stdout.read(1) == b""
    assert renderer_helper == [folder]
    assert not folder.exists()


def test_inversion_without_canvas_keeps_uncovered_pixels_white() -> None:
    edge = inverted_expectation(_page((200, 0, 0, 128)), canvas=False)
    blank = inverted_expectation(_page((0, 0, 0, 0)), canvas=False)
    opaque = inverted_expectation(_page((200, 10, 0, 255)), canvas=False)

    assert edge[0, 0].tolist() == [round(255 - 128 / 255 * 200), 255, 255]
    assert blank[0, 0].tolist() == [255, 255, 255]
    assert opaque[0, 0].tolist() == [55, 245, 255]


def test_color_tier_distinguishes_canvas_modes() -> None:
    original = _page((200, 10, 0, 128))
    without_canvas = _page((55, 245, 255, 128))

    assert color_tier(original, without_canvas, canvas=False).status == "PASS"
    assert color_tier(original, without_canvas).status == "FAIL"


def test_inversion_coverage_fails_when_the_canvas_is_missing() -> None:
    original = _page((0, 0, 0, 0))
    missing = _page((0, 0, 0, 0))

    assert geometry_tier(original, missing, require_coverage=True).status == "FAIL"
    assert color_tier(original, missing).status == "FAIL"


def test_classifier_observes_images_but_not_image_masks(
    make_pdf: Callable[..., Path], make_image: Callable[..., pikepdf.Stream]
) -> None:
    def resources(mask: bool) -> Callable[[pikepdf.Pdf], pikepdf.Dictionary]:
        def build(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
            image = make_image(pdf, b"\x00", width=1, height=1, color_space=None, bpc=None)
            if mask:
                image.ImageMask = True
            return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))

        return build

    image = make_pdf(b"/Im0 Do", name="image.pdf", resources=resources(mask=False))
    stencil = make_pdf(b"/Im0 Do", name="mask.pdf", resources=resources(mask=True))

    assert classify_page(image.read_bytes(), 0).reasons == ("image_observe",)
    assert classify_page(stencil.read_bytes(), 0).simple


def test_classifier_observes_inline_images_in_pages_and_forms(
    make_pdf: Callable[..., Path],
) -> None:
    inline = b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI"
    stencil = b"BI /W 1 /H 1 /IM true /BPC 1 ID x EI"

    def form_resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(inline)
        form.Type = pikepdf.Name.XObject
        form.Subtype = pikepdf.Name.Form
        form.BBox = pikepdf.Array([0, 0, 1, 1])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm0=form))

    page = make_pdf(inline, name="inline.pdf")
    mask = make_pdf(stencil, name="stencil.pdf")
    form = make_pdf(b"/Fm0 Do", name="form.pdf", resources=form_resources)

    assert classify_page(page.read_bytes(), 0).reasons == ("image_observe",)
    assert classify_page(mask.read_bytes(), 0).simple
    assert classify_page(form.read_bytes(), 0).reasons == ("image_observe",)


def test_classifier_rejects_overflowing_content_predictor() -> None:
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        content = pdf.make_stream(b"")
        content.write(zlib.compress(b"\x00"), filter=pikepdf.Name.FlateDecode)
        content.DecodeParms = pikepdf.Dictionary(
            Predictor=10, Colors=536870913, Columns=1, BitsPerComponent=8
        )
        page.obj.Contents = content
        stream = BytesIO()
        pdf.save(stream)

    assert classify_page(stream.getvalue(), 0).reasons == ("invalid_content",)


def test_drift_compares_color_only_where_engines_agreed() -> None:
    white = _page((255, 255, 255, 255))
    gray = _page((128, 128, 128, 255))
    black = _page((0, 0, 0, 255))
    edge = (_page((40, 40, 40, 120)), _page((40, 40, 40, 110)))
    inverted_edge = (_page((215, 215, 215, 120)), _page((215, 215, 215, 110)))
    uncovered = (_page((215, 215, 215, 120)), _page((215, 215, 215, 90)))

    # Engines that disagreed on the original give no basis for comparing the output color.
    assert drift_tier(white, black, gray, white).status == "PASS"
    # Where they agreed, one engine reading the output differently fails.
    assert drift_tier(white, black, white, gray).status == "FAIL"
    assert drift_tier(edge[0], inverted_edge[0], edge[1], inverted_edge[1]).status == "PASS"
    assert drift_tier(edge[0], uncovered[0], edge[1], uncovered[1]).status == "FAIL"


def test_on_page_excludes_partly_covered_edge_pixels() -> None:
    page = _page((0, 0, 0, 255))

    assert on_page(page).all()
    assert on_page(replace(page, page_extent_px=(2.0, 2.0))).all()
    partial = on_page(replace(page, page_extent_px=(1.28, 1.89)))
    assert partial.tolist() == [[True, False], [False, False]]


def test_canvas_tiers_ignore_partly_covered_edge_pixels() -> None:
    original = replace(_page((0, 0, 0, 0)), page_extent_px=(1.5, 2.0))
    output = _page((0, 0, 0, 255))
    output.rgba[:, 1, 3] = 128
    output = replace(output, page_extent_px=(1.5, 2.0))

    assert geometry_tier(original, output, background_added=True).status == "PASS"
    assert color_tier(original, output).status == "PASS"
    assert drift_tier(original, output, original, output).status == "PASS"
    full = replace(output, page_extent_px=(2.0, 2.0))
    assert geometry_tier(original, full, background_added=True).status == "FAIL"


def test_canvas_coverage_allows_one_level_only_where_the_original_was_translucent() -> None:
    original = _page((0, 0, 0, 254))
    short = _page((0, 0, 0, 254))

    assert geometry_tier(original, short, background_added=True).status == "PASS"
    assert geometry_tier(original, _page((0, 0, 0, 253)), background_added=True).status == "FAIL"
    opaque = _page((0, 0, 0, 255))
    assert geometry_tier(opaque, short, background_added=True).status == "FAIL"


def test_classifier_marks_content_that_needs_an_unavailable_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(_content: object) -> list[object]:
        raise pikepdf.DependencyError("jbig2dec - not installed or not found")

    monkeypatch.setattr(pikepdf, "parse_content_stream", unavailable)
    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(612, 792)).obj.Contents = pdf.make_stream(b"0 g")
        stream = BytesIO()
        pdf.save(stream)

    assert classify_page(stream.getvalue(), 0).reasons == ("undecodable_content",)
