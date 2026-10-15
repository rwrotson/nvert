from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from nvert_qa.engines import RenderedPage, TextChar
from nvert_qa.tolerances import tolerances

type Status = Literal["PASS", "FAIL", "ENGINE_MISMATCH", "UNSTABLE", "RENDER_UNAVAILABLE"]
_MAX_COMPONENT_PIXELS = 100_000
_MAX_COMPONENTS = 100
_CHANNEL_MAX = 255
_RGB_DIMENSIONS = 3


@dataclass(frozen=True, slots=True)
class TierResult:
    """Record one oracle tier and its absolute differences."""

    tier: str
    status: Status
    failing_pixels: int = 0
    max_delta: int = 0
    boxes: tuple[tuple[int, int, int, int], ...] = ()
    reason: str = ""


def _failure_boxes(mask: NDArray[np.bool_]) -> tuple[tuple[int, int, int, int], ...]:
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return ()
    if len(xs) > _MAX_COMPONENT_PIXELS:
        return ((int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1)),)
    pending = set(zip(xs.tolist(), ys.tolist(), strict=True))
    boxes = []
    while pending:
        start = pending.pop()
        queue = [start]
        left = right = start[0]
        top = bottom = start[1]
        while queue:
            x, y = queue.pop()
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            for next_pixel in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if next_pixel in pending:
                    pending.remove(next_pixel)
                    queue.append(next_pixel)
        boxes.append((left, top, right + 1, bottom + 1))
        if len(boxes) == _MAX_COMPONENTS:
            break
    return tuple(boxes)


def _compare_pixels(
    tier: str, actual: NDArray[np.uint8], expected: NDArray[np.uint8], tolerance: int
) -> TierResult:
    if actual.shape != expected.shape:
        return TierResult(tier, "FAIL", reason="render dimensions differ")
    delta = np.abs(actual.astype(np.int16) - expected.astype(np.int16))
    mask = np.any(delta > tolerance, axis=2) if delta.ndim == _RGB_DIMENSIONS else delta > tolerance
    count = int(np.count_nonzero(mask))
    return TierResult(
        tier,
        "FAIL" if count else "PASS",
        count,
        int(delta.max(initial=0)),
        _failure_boxes(mask),
    )


def _same_identity(original: RenderedPage, output: RenderedPage) -> bool:
    return original.identity == output.identity


def identity_tier(original: RenderedPage, output: RenderedPage) -> TierResult:
    """Require exact RGBA identity for a no-op or untouched page."""
    if not _same_identity(original, output):
        return TierResult("T0", "ENGINE_MISMATCH")
    return _compare_pixels("T0", output.rgba, original.rgba, 0)


def _same_text(first: tuple[TextChar, ...], second: tuple[TextChar, ...]) -> bool:
    return len(first) == len(second) and all(
        left.value == right.value
        and all(
            abs(a - b) <= tolerances().t1_box_pt for a, b in zip(left.box, right.box, strict=True)
        )
        for left, right in zip(first, second, strict=True)
    )


def geometry_tier(
    original: RenderedPage, output: RenderedPage, *, background_added: bool = False
) -> TierResult:
    """Check coverage, text, and available vector operation boxes."""
    if not _same_identity(original, output):
        return TierResult("T1", "ENGINE_MISMATCH")
    if not _same_text(original.text, output.text):
        return TierResult("T1", "FAIL", reason="text characters or boxes differ")
    old_boxes = original.vector_bboxes
    new_boxes = output.vector_bboxes
    if background_added and new_boxes:
        new_boxes = new_boxes[1:]
    if len(old_boxes) != len(new_boxes) or any(
        first[0] != second[0]
        or any(
            abs(a - b) > tolerances().t1_box_pt for a, b in zip(first[1], second[1], strict=True)
        )
        for first, second in zip(old_boxes, new_boxes, strict=True)
    ):
        return TierResult("T1", "FAIL", reason="vector operation boxes differ")
    if background_added:
        alpha = output.rgba[:, :, 3]
        if not np.all(alpha == _CHANNEL_MAX):
            return TierResult("T1", "FAIL", reason="background does not cover page")
        return TierResult("T1", "PASS")
    return _compare_pixels("T1", output.rgba[:, :, 3], original.rgba[:, :, 3], 0)


def color_tier(
    original: RenderedPage,
    output: RenderedPage,
    *,
    tolerance: int | None = None,
    observe: bool = False,
) -> TierResult:
    """Compare inversion with an independently calculated white-canvas expectation."""
    if not _same_identity(original, output):
        return TierResult("T2", "ENGINE_MISMATCH")
    source = original.rgba.astype(np.float64)
    alpha = source[:, :, 3:4] / 255.0
    composited = np.rint(alpha * source[:, :, :3] + (1 - alpha) * 255).astype(np.uint8)
    expected = 255 - composited
    actual = output.rgba[:, :, :3]
    limit = tolerances().t2_channel if tolerance is None else tolerance
    result = _compare_pixels("T2", actual, expected, limit)
    if observe and result.status == "FAIL":
        return TierResult(
            "T2", "PASS", result.failing_pixels, result.max_delta, result.boxes, "observe"
        )
    return result


def drift_tier(
    pdfium_original: RenderedPage,
    pdfium_output: RenderedPage,
    mupdf_original: RenderedPage,
    mupdf_output: RenderedPage,
    *,
    tolerance: int | None = None,
) -> TierResult:
    """Reject an increase in cross-engine RGBA disagreement."""
    if not _same_identity(pdfium_original, pdfium_output) or not _same_identity(
        mupdf_original, mupdf_output
    ):
        return TierResult("T3", "ENGINE_MISMATCH")
    shapes = {
        page.rgba.shape for page in (pdfium_original, pdfium_output, mupdf_original, mupdf_output)
    }
    if len(shapes) != 1:
        return TierResult("T3", "FAIL", reason="engine render dimensions differ")
    before = np.abs(pdfium_original.rgba.astype(np.int16) - mupdf_original.rgba.astype(np.int16))
    after = np.abs(pdfium_output.rgba.astype(np.int16) - mupdf_output.rgba.astype(np.int16))
    growth = np.maximum(after - before, 0).astype(np.uint8)
    limit = tolerances().t3_channel if tolerance is None else tolerance
    return _compare_pixels("T3", growth, np.zeros_like(growth), limit)
