from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from nvert_qa.engines import IMAGE_DIMENSIONS, RenderedPage, TextChar
from nvert_qa.tolerances import tolerances

type Status = Literal[
    "PASS", "FAIL", "SKIPPED", "ENGINE_MISMATCH", "UNSTABLE", "RENDER_UNAVAILABLE"
]
_MAX_COMPONENT_PIXELS = 100_000
_MAX_COMPONENTS = 100
_CHANNEL_MAX = 255


_OPAQUE = 255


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
    exceeded = delta > tolerance
    mask = np.any(exceeded, axis=2) if delta.ndim == IMAGE_DIMENSIONS else exceeded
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


# A pixel counts as on the page when the page covers at least this share of its width or height.
_FULL_PIXEL = 1 - 1e-6


def on_page(page: RenderedPage) -> NDArray[np.bool_]:
    """Mark fully covered pixels, excluding any fractional outer row or column."""
    rows, columns = page.rgba.shape[:2]
    mask = np.ones((rows, columns), dtype=np.bool_)
    if page.page_extent_px is not None:
        width, height = page.page_extent_px
        mask[:, np.arange(columns) + _FULL_PIXEL > width] = False
        partial_rows = np.arange(rows) + _FULL_PIXEL > height
        if page.identity.name == "pdfkit":
            # PDFKit places the fractional page row at the top of its bitmap.
            mask[: np.count_nonzero(partial_rows), :] = False
        else:
            mask[partial_rows, :] = False
    return mask


# MuPDF logs consecutive text of one color as one entry, so a color change between two text
# paints splits it; the character boxes compared above already fix the text geometry.
_GROUPED_TEXT_KINDS = frozenset({"fill-text", "stroke-text", "ignore-text"})


def _drawn_boxes(
    boxes: tuple[tuple[str, tuple[float, float, float, float]], ...],
) -> tuple[tuple[str, tuple[float, float, float, float]], ...]:
    return tuple(box for box in boxes if box[0] not in _GROUPED_TEXT_KINDS)


def geometry_tier(
    original: RenderedPage,
    output: RenderedPage,
    *,
    background_added: bool = False,
    require_coverage: bool = False,
) -> TierResult:
    """Check coverage, text, and available vector operation boxes."""
    if not _same_identity(original, output):
        return TierResult("T1", "ENGINE_MISMATCH")
    if not _same_text(original.text, output.text):
        return TierResult("T1", "FAIL", reason="text characters or boxes differ")
    old_boxes = _drawn_boxes(original.vector_bboxes)
    new_boxes = _drawn_boxes(output.vector_bboxes)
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
    if background_added or require_coverage:
        # Engines antialias a page-sized fill where a pixel lies partly beyond the page edge.
        inside = on_page(output)
        alpha = output.rgba[:, :, 3].astype(np.int16)
        # MuPDF composites an isolated group over an opaque backdrop with 8-bit rounding, so
        # coverage the original already lacked may stay one level short of opaque.
        partial = original.rgba[:, :, 3] < _CHANNEL_MAX
        floor = np.where(partial, _CHANNEL_MAX - tolerances().t1_canvas_alpha, _CHANNEL_MAX)
        if alpha.shape != floor.shape or not np.all(alpha[inside] >= floor[inside]):
            return TierResult("T1", "FAIL", reason="background does not cover page")
        return TierResult("T1", "PASS")
    return _compare_pixels("T1", output.rgba[:, :, 3], original.rgba[:, :, 3], 0)


def composited_over_white(page: RenderedPage) -> NDArray[np.uint8]:
    """Composite a transparent render over the white viewer canvas."""
    source = page.rgba.astype(np.float64)
    alpha = source[:, :, 3:4] / 255.0
    return np.rint(alpha * source[:, :, :3] + (1 - alpha) * 255).astype(np.uint8)


def inverted_expectation(
    original: RenderedPage,
    preserved: NDArray[np.bool_] | None = None,
    *,
    canvas: bool = True,
) -> NDArray[np.uint8]:
    """Predict inverted RGB, keeping preserved regions such as skipped images unchanged."""
    composited = composited_over_white(original)
    # With a black canvas the expectation is `255 - C` for the original composite `C`. Without
    # one, inverting every paint turns premultiplied color `P` into `255 * a - P`, which
    # composites over the white viewer canvas to `255 - a * c` for straight color `c`.
    if canvas:
        expected = 255 - composited
    else:
        source = original.rgba.astype(np.float64)
        expected = np.rint(255 - source[:, :, 3:4] / 255.0 * source[:, :, :3]).astype(np.uint8)
    if preserved is not None:
        expected[preserved] = composited[preserved]
    return expected


def edge_mask(rgb: NDArray[np.uint8], radius: int) -> NDArray[np.bool_]:
    """Mark pixels within the radius of a color change in the image."""
    edges = np.zeros(rgb.shape[:2], dtype=np.bool_)
    horizontal = np.any(rgb[:, 1:] != rgb[:, :-1], axis=2)
    vertical = np.any(rgb[1:] != rgb[:-1], axis=2)
    edges[:, 1:] |= horizontal
    edges[:, :-1] |= horizontal
    edges[1:] |= vertical
    edges[:-1] |= vertical
    for _ in range(radius):
        grown = edges.copy()
        grown[1:] |= edges[:-1]
        grown[:-1] |= edges[1:]
        grown[:, 1:] |= edges[:, :-1]
        grown[:, :-1] |= edges[:, 1:]
        edges = grown
    return edges


def _exclude_edges(
    original: RenderedPage, actual: NDArray[np.uint8], expected: NDArray[np.uint8]
) -> None:
    """Replace edge pixels that the oracle cannot predict with their expectation."""
    limits = tolerances()
    # Non-affine maps, and engines that round each composited layer to 8 bits, are only
    # predictable away from antialiased edges of the original.
    ignored = edge_mask(composited_over_white(original), limits.t2_edge_erosion_px)
    # MuPDF blends the shared edge of abutting fills toward the backdrop, which shows only
    # once inverted; near such output-only edges, small deviations are seams, not defects.
    deviation = np.abs(actual.astype(np.int16) - expected.astype(np.int16)).max(axis=2)
    seams = edge_mask(actual, limits.t2_edge_erosion_px) & (
        deviation <= limits.t2_output_edge_channel
    )
    ignored |= seams
    actual[ignored] = expected[ignored]


def color_tier(  # noqa: PLR0913 - each option selects an independent oracle rule
    original: RenderedPage,
    output: RenderedPage,
    *,
    preserved: NDArray[np.bool_] | None = None,
    exclude_edges: bool = False,
    tolerance: int | None = None,
    observe: bool = False,
    canvas: bool = True,
) -> TierResult:
    """Compare inversion with an independently calculated expectation over the viewer canvas."""
    if not _same_identity(original, output):
        return TierResult("T2", "ENGINE_MISMATCH")
    if preserved is not None and preserved.shape != original.rgba.shape[:2]:
        raise ValueError("preserved mask does not match the render")
    expected = inverted_expectation(original, preserved, canvas=canvas)
    # A viewer shows the output over its white canvas, so a missing background stays visible.
    actual = composited_over_white(output)
    limit = tolerances().t2_channel if tolerance is None else tolerance
    if actual.shape == expected.shape:
        # A pixel partly beyond the page edge shows the canvas fill only in part.
        outside = ~(on_page(original) & on_page(output))
        actual[outside] = expected[outside]
    if exclude_edges and actual.shape == expected.shape:
        _exclude_edges(original, actual, expected)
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
    """Require engines that agree on the original to agree on the output."""
    if not _same_identity(pdfium_original, pdfium_output) or not _same_identity(
        mupdf_original, mupdf_output
    ):
        return TierResult("T3", "ENGINE_MISMATCH")
    if (
        pdfium_original.rgba.shape != pdfium_output.rgba.shape
        or mupdf_original.rgba.shape != mupdf_output.rgba.shape
    ):
        return TierResult("T3", "FAIL", reason="output render dimensions differ")
    if pdfium_original.rgba.shape != mupdf_original.rgba.shape:
        # The engines already size the original differently (for example `/UserUnit` or a
        # degenerate `/CropBox`), so there is no per-pixel disagreement to compare; T0 still
        # compares each engine's output with its own original.
        return TierResult("T3", "SKIPPED", reason="engines disagree on original dimensions")
    limit = tolerances().t3_channel if tolerance is None else tolerance
    renders = (pdfium_original, mupdf_original, pdfium_output, mupdf_output)
    before = np.abs(pdfium_original.rgba.astype(np.int16) - mupdf_original.rgba.astype(np.int16))
    after = np.abs(pdfium_output.rgba.astype(np.int16) - mupdf_output.rgba.astype(np.int16))
    # Coverage does not depend on paint color, so alpha disagreement must not grow anywhere.
    growth = np.zeros(after.shape, dtype=np.uint8)
    growth[:, :, 3] = np.maximum(after[:, :, 3] - before[:, :, 3], 0)
    # Pixels partly beyond the page edge show only part of a page-sized fill.
    inside = np.logical_and.reduce([on_page(page) for page in renders])
    growth[~inside] = 0
    # Color is compared only where the engines agree on the original pixel. Elsewhere a color
    # change rescales a disagreement the original already had. Translucent pixels and color
    # edges of any render are excluded because engines antialias and composite them with
    # different 8-bit rounding.
    radius = tolerances().t2_edge_erosion_px
    comparable = (
        inside
        & np.all(before[:, :, :3] <= limit, axis=2)
        & np.logical_and.reduce([page.rgba[:, :, 3] == _OPAQUE for page in renders])
        & ~np.logical_or.reduce(
            [edge_mask(composited_over_white(page), radius) for page in renders]
        )
    )
    growth[:, :, :3] = np.where(comparable[:, :, None], after[:, :, :3], 0)
    return _compare_pixels("T3", growth, np.zeros_like(growth), limit)
