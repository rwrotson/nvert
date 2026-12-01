import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal, final

from nvert.services.pdf.colors import RGB8, ColorValue, format_number
from nvert.services.pdf.native import NativePage
from nvert.services.pdf.types import PageGeometry, PageGroup

type BackgroundKind = Literal["explicit", "implicit", "ambiguous"]
type _Point = tuple[float, float]
type _Matrix = tuple[float, float, float, float, float, float]
type _FloatBox = tuple[float, float, float, float]

# A proof tolerates gaps of this many default user space units, far below a device pixel.
COVER_TOLERANCE: Final[float] = 1e-3
_FILL_KINDS: Final[frozenset[str]] = frozenset(
    {"path_fill", "path_stroke", "path_fill_stroke", "stencil_mask"}
)
_CANVAS_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceRGB", "/DeviceGray"})
# Black and white survive the conversion into these spaces and back to the screen.
_CONVERTED_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceCMYK", "/CalRGB", "/CalGray"})
_GRAY_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceGray", "/CalGray"})
_EXTREME_CANVASES: Final[frozenset[RGB8]] = frozenset({(0, 0, 0), (255, 255, 255)})


@dataclass(frozen=True, slots=True)
class PageBackground:
    """Classify what lies behind a page's content."""

    page_index: int
    kind: BackgroundKind
    # The native paint index of a proven explicit background.
    paint: int | None = None
    # An opaque image covers the visible page; a canvas under it stays hidden.
    opaque_image: bool = False
    # The span of the paint or image that makes the background ambiguous.
    span: int | None = None
    reason: str = ""


def _apply(matrix: _Matrix, x: float, y: float) -> _Point:
    a, b, c, d, e, f = matrix
    return (a * x + c * y + e, b * x + d * y + f)


def _contains(corners: list[_Point], point: _Point) -> bool:
    """Report whether a convex quadrilateral contains a point within the tolerance."""
    area = sum(
        corners[i][0] * corners[(i + 1) % 4][1] - corners[(i + 1) % 4][0] * corners[i][1]
        for i in range(4)
    )
    if not math.isfinite(area) or area == 0:
        return False
    orientation = 1.0 if area > 0 else -1.0
    for index in range(4):
        start, end = corners[index], corners[(index + 1) % 4]
        edge = (end[0] - start[0], end[1] - start[1])
        # A nonzero finite area gives every edge a nonzero finite length.
        length = math.hypot(*edge)
        cross = edge[0] * (point[1] - start[1]) - edge[1] * (point[0] - start[0])
        if orientation * cross / length < -COVER_TOLERANCE:
            return False
    return True


def covers(matrix: _Matrix, rect: _FloatBox, box: _FloatBox) -> bool:
    """Report whether a rectangle under a matrix contains every corner of a box."""
    x0, y0, x1, y1 = rect
    corners = [_apply(matrix, x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    return all(
        _contains(corners, point)
        for point in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))
    )


def _bounds_cover(bounds: _FloatBox, box: _FloatBox) -> bool:
    return (
        bounds[0] <= box[0] + COVER_TOLERANCE
        and bounds[1] <= box[1] + COVER_TOLERANCE
        and bounds[2] >= box[2] - COVER_TOLERANCE
        and bounds[3] >= box[3] - COVER_TOLERANCE
    )


def _box_events(
    boxes: list[_FloatBox], page: _FloatBox
) -> tuple[list[tuple[float, float, float, int]], list[float]]:
    """Clip boxes to a page and return their horizontal sweep events."""
    events: list[tuple[float, float, float, int]] = []
    ys = {page[1], page[3]}
    for box in boxes:
        x0, y0 = max(box[0] - COVER_TOLERANCE, page[0]), max(box[1] - COVER_TOLERANCE, page[1])
        x1, y1 = min(box[2] + COVER_TOLERANCE, page[2]), min(box[3] + COVER_TOLERANCE, page[3])
        if x0 >= x1 or y0 >= y1:
            continue
        events.extend(((x0, y0, y1, 1), (x1, y0, y1, -1)))
        ys.update((y0, y1))
    return sorted(events), sorted(ys)


@final
class _IntervalCover:
    def __init__(self, edges: list[float]) -> None:
        self.edges = edges
        self.indexes = {value: index for index, value in enumerate(edges)}
        self.counts = [0] * (4 * len(edges))
        self.full = [False] * (4 * len(edges))

    def update(self, bottom: float, top: float, delta: int) -> None:
        self._update(1, (0, len(self.edges) - 1), (self.indexes[bottom], self.indexes[top]), delta)

    def _update(
        self, node: int, span: tuple[int, int], target: tuple[int, int], delta: int
    ) -> None:
        start, end = span
        low, high = target
        if low <= start and end <= high:
            self.counts[node] += delta
        else:
            middle = (start + end) // 2
            if low < middle:
                self._update(node * 2, (start, middle), target, delta)
            if high > middle:
                self._update(node * 2 + 1, (middle, end), target, delta)
        self.full[node] = self.counts[node] > 0 or (
            start + 1 < end and self.full[node * 2] and self.full[node * 2 + 1]
        )


def _boxes_cover(boxes: list[_FloatBox], page: _FloatBox) -> bool:
    """Check whether the union of clipped axis-aligned bounds covers a page."""
    events, edges = _box_events(boxes, page)
    if not events:
        return False
    cover = _IntervalCover(edges)

    previous = page[0]
    for x, y0, y1, delta in events:
        if x > previous and not cover.full[1]:
            return False
        cover.update(y0, y1, delta)
        previous = x
    return previous >= page[2]


def _float_box(box: tuple[Decimal, Decimal, Decimal, Decimal]) -> _FloatBox:
    return (float(box[0]), float(box[1]), float(box[2]), float(box[3]))


def _rect(x: float, y: float, width: float, height: float) -> _FloatBox:
    return (min(x, x + width), min(y, y + height), max(x, x + width), max(y, y + height))


def _proof_failure(page: NativePage, box: _FloatBox) -> str | None:
    """Return why the first mark is not a provable background, or None when it is."""
    candidate = page.background
    if candidate.kind != "path_fill":
        return "the first mark is not a fill"
    checks = (
        (candidate.geometry_known and candidate.single_rect, "the fill is not one rectangle"),
        (not candidate.clipped, "the fill is clipped"),
        (not candidate.transparent, "the fill is transparent or blended"),
        (not candidate.optional, "the fill is optional content"),
        (not candidate.grouped, "the fill is inside a transparency group"),
        (covers(candidate.ctm, _rect(*candidate.rect), box), "the fill does not cover the page"),
        (
            all(covers(clip.matrix, clip.box, box) for clip in candidate.clips),
            "a Form bounding box clips the fill",
        ),
    )
    return next((reason for passed, reason in checks if not passed), None)


def _page_mark(page: NativePage, invocation: int) -> bool:
    """Report whether an invocation can hide page content below it."""
    owner = page.invocations[invocation]
    # Text shows have separate cross-axis coverage records, including Type 3 glyphs.
    # Annotations draw above the page and are recolored with it; they never hide it.
    return owner.kind != "type3_glyph" and not owner.annotation


def _axis_aligned_image(matrix: _Matrix) -> bool:
    """Report whether a unit-square image occupies its axis-aligned bounds."""
    a, b, c, d, _, _ = matrix
    return (b == 0 and c == 0) or (a == 0 and d == 0)


def _text_covering_marks(page: NativePage, box: _FloatBox) -> list[tuple[int, str]]:
    """Return text shows that lack a proof of a visible page strip."""
    return [
        (use.operator_span, "text may cover the page")
        for use in page.text_coverage
        if _page_mark(page, use.invocation)
        and (
            use.axis == "unknown"
            or use.extent
            >= (box[2] - box[0] if use.axis == "x" else box[3] - box[1]) - COVER_TOLERANCE
        )
    ]


def _covering_marks(page: NativePage, box: _FloatBox, proven: int | None) -> list[tuple[int, str]]:
    """Return the spans of fills, shadings, and opaque images that may cover the page."""
    marks: list[tuple[int, str]] = []
    bounded: list[tuple[int, _FloatBox]] = []
    candidates = [
        (paint.operator_span, paint.invocation, paint.bbox, "a fill may cover the page")
        for index, paint in enumerate(page.paints)
        if index != proven and paint.kind in _FILL_KINDS
    ]
    # A shading fills its whole clip; soft-mask content only defines coverage.
    candidates.extend(
        (shading.operator_span, shading.invocation, shading.bbox, "a shading may cover the page")
        for shading in page.shadings
        if shading.kind == "direct" and not shading.protected_role
    )
    candidates.extend(
        (image.operator_span, image.invocation, image.bbox, "an opaque image may cover the page")
        for image in page.images
        if image.opaque
    )
    for span, invocation, bounds, reason in candidates:
        if not _page_mark(page, invocation):
            continue
        if bounds is None or _bounds_cover(bounds, box):
            marks.append((span, reason))
        else:
            bounded.append((span, bounds))
    marks.extend(_text_covering_marks(page, box))
    if not marks and bounded and _boxes_cover([bounds for _, bounds in bounded], box):
        marks.append((min(span for span, _ in bounded), "combined marks may cover the page"))
    return sorted(marks)


def classify(page: NativePage, geometry: PageGeometry | None) -> PageBackground:
    """Classify a page's background from its native facts and visible box."""
    if geometry is None:
        return PageBackground(page.page_index, "ambiguous", reason="the page has no valid boxes")
    box = _float_box(geometry.crop_box)
    eligible_images = [
        image
        for image in page.images
        if image.opaque
        and image.canvas_cover_eligible
        and image.bbox is not None
        and _page_mark(page, image.invocation)
    ]
    opaque_image = any(covers(image.ctm, (0.0, 0.0, 1.0, 1.0), box) for image in eligible_images)
    if not opaque_image:
        opaque_image = _boxes_cover(
            [
                image.bbox
                for image in eligible_images
                if image.bbox is not None and _axis_aligned_image(image.ctm)
            ],
            box,
        )
    failure = _proof_failure(page, box)
    proven = page.background.paint if failure is None else None
    marks = _covering_marks(page, box, proven)
    if marks:
        span, reason = marks[0]
        if proven is not None:
            reason = "a later mark may hide the background"
        return PageBackground(page.page_index, "ambiguous", None, opaque_image, span, reason)
    if proven is not None:
        return PageBackground(page.page_index, "explicit", proven, opaque_image)
    return PageBackground(page.page_index, "implicit", None, opaque_image)


def canvas_failure(geometry: PageGeometry | None, color: RGB8) -> str | None:
    """Return why a canvas fill cannot represent the color on a page, or None."""
    if geometry is None:
        return "the page has no valid boxes"
    group = geometry.group
    if group is None:
        return None
    space = group.space if group.space_present else "/DeviceRGB"
    gray = space in _GRAY_GROUP_SPACES or (space == "/ICCBased" and group.components == 1)
    exact = space in _CANVAS_GROUP_SPACES or color in _EXTREME_CANVASES
    checks = (
        (not group.knockout, "a knockout page group would knock out the canvas"),
        (_qualified_group_space(group, space), "the page group composites in an unsupported space"),
        (exact, "the page group space converts only a black or white canvas exactly"),
        (
            not gray or color[0] == color[1] == color[2],
            "a gray page group cannot show a colored canvas",
        ),
    )
    return next((reason for passed, reason in checks if not passed), None)


def _qualified_group_space(group: PageGroup, space: str | None) -> bool:
    if space == "/ICCBased":
        return group.components in (1, 3, 4)
    return space in _CANVAS_GROUP_SPACES or space in _CONVERTED_GROUP_SPACES


def canvas_program(geometry: PageGeometry, color: RGB8, *, tagged: bool) -> bytes:
    """Write a balanced content stream that fills the MediaBox with an sRGB color."""
    x0, y0, x1, y1 = geometry.media_box
    rectangle = b" ".join(format_number(value) for value in (x0, y0, x1 - x0, y1 - y0))
    lines = [b"q"]
    if tagged:
        lines.append(b"/Artifact BMC")
    lines += [
        ColorValue.from_rgb8(color, "DeviceRGB").operands() + b" rg",
        rectangle + b" re",
        b"f",
    ]
    if tagged:
        lines.append(b"EMC")
    lines.append(b"Q")
    return b"\n".join(lines) + b"\n"
