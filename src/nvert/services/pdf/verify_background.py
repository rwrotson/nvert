import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, Literal, final

from pypdf.generic import ContentStream, FloatObject, NameObject, NumberObject, PdfObject

from nvert.services.pdf.errors import VerificationError
from nvert.services.pdf.types import PageGeometry

# Deliberately independent of background.py so a classifier defect cannot certify itself.

type Matrix = tuple[float, float, float, float, float, float]
type FloatBox = tuple[float, float, float, float]
type Classification = Literal["explicit", "implicit", "ambiguous"]

IDENTITY: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
# The same gap a proof tolerates in default user space units (Section 6.3).
_GAP: Final[float] = 1e-3
# Canvas operands are written exactly; pypdf parses them as floats.
_OPERAND_TOLERANCE: Final[float] = 1e-6
_COVERING_KINDS: Final[frozenset[str]] = frozenset(
    {"path_fill", "path_stroke", "path_fill_stroke", "stencil_mask", "shading"}
)
# Page group spaces that show any canvas color exactly, that convert only black and white
# exactly, and that show only gray.
_EXACT_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceRGB", "/DeviceGray"})
_CONVERTING_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceCMYK", "/CalRGB", "/CalGray"})
_GRAY_GROUP_SPACES: Final[frozenset[str]] = frozenset({"/DeviceGray", "/CalGray"})
_ICC_GROUP_COMPONENTS: Final[frozenset[int]] = frozenset({1, 3, 4})
_EXTREME_COLORS: Final[frozenset[tuple[int, int, int]]] = frozenset({(0, 0, 0), (255, 255, 255)})
_GRAY_ICC_COMPONENTS: Final[int] = 1


def _fail(message: str) -> VerificationError:
    return VerificationError(message, check="canvas")


def compose(first: Matrix, second: Matrix) -> Matrix:
    """Return the matrix that applies `first`, then `second`."""
    a, b, c, d, e, f = first
    p, q, r, s, t, u = second
    return (
        a * p + b * r,
        a * q + b * s,
        c * p + d * r,
        c * q + d * s,
        e * p + f * r + t,
        e * q + f * s + u,
    )


def transform(matrix: Matrix, x: float, y: float) -> tuple[float, float]:
    """Map a point through a matrix."""
    a, b, c, d, e, f = matrix
    return (a * x + c * y + e, b * x + d * y + f)


def finite(values: Sequence[float]) -> bool:
    """Report whether every value is finite."""
    return all(math.isfinite(value) for value in values)


def numbers(operands: Sequence[PdfObject], count: int) -> tuple[float, ...] | None:
    """Read exactly `count` finite numeric operands."""
    values = tuple(
        float(item) for item in operands if isinstance(item, (NumberObject, FloatObject))
    )
    return values if len(values) == len(operands) == count and finite(values) else None


def unit_square(matrix: Matrix) -> FloatBox | None:
    """Return the bounds of the unit square under a matrix, if finite."""
    points = [transform(matrix, x, y) for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    box = (min(xs), min(ys), max(xs), max(ys))
    return box if finite(box) else None


def box_bounds(matrix: Matrix, box: FloatBox) -> FloatBox | None:
    """Return the bounds of a box under a matrix, if finite."""
    points = [
        transform(matrix, x, y)
        for x, y in ((box[0], box[1]), (box[2], box[1]), (box[0], box[3]), (box[2], box[3]))
    ]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    bounds = (min(xs), min(ys), max(xs), max(ys))
    return bounds if finite(bounds) else None


def narrow_clip(clip: FloatBox | None, box: FloatBox | None) -> FloatBox | None:
    """Intersect clip bounds with a box; an unbounded box keeps the clip, which only shrinks."""
    if box is None:
        return clip
    if clip is None:
        return box
    x0, y0 = max(clip[0], box[0]), max(clip[1], box[1])
    return (x0, y0, max(x0, min(clip[2], box[2])), max(y0, min(clip[3], box[3])))


@dataclass(slots=True)
class PathShape:
    """Collect the transformed bounds and shape of the path under construction."""

    open: bool = False
    valid: bool = False
    bounds: list[float] | None = None
    rects: int = 0
    others: int = 0
    rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

    def begin(self) -> None:
        """Start a path object unless one is open."""
        if not self.open:
            self.open, self.valid, self.bounds, self.rects, self.others = True, True, None, 0, 0

    def add(self, matrix: Matrix, operator: bytes, operands: Sequence[PdfObject]) -> None:
        """Extend the path with one construction operator."""
        self.begin()
        if operator == b"re":
            self.rects += 1
            values = numbers(operands, 4)
            if values is None:
                self.valid = False
                return
            x, y, width, height = values
            self.rect = (x, y, width, height)
            points = [(x, y), (x + width, y), (x, y + height), (x + width, y + height)]
        else:
            self.others += 1
            if operator == b"h":
                return
            count = {b"c": 6, b"v": 4, b"y": 4}.get(operator, 2)
            values = numbers(operands, count)
            if values is None:
                self.valid = False
                return
            points = list(zip(values[::2], values[1::2], strict=True))
        for x, y in points:
            px, py = transform(matrix, x, y)
            if self.bounds is None:
                self.bounds = [px, py, px, py]
            else:
                self.bounds = [
                    min(self.bounds[0], px),
                    min(self.bounds[1], py),
                    max(self.bounds[2], px),
                    max(self.bounds[3], py),
                ]

    def close(self, *, known: bool) -> tuple[FloatBox | None, bool]:
        """End the path; return its bounds and whether it is exactly one rectangle."""
        if not self.open:
            self.valid, self.bounds, self.rects, self.others = False, None, 0, 0
        box = (
            tuple(self.bounds)
            if self.open and self.valid and known and self.bounds and finite(self.bounds)
            else None
        )
        single = self.valid and self.rects == 1 and self.others == 0
        self.open = False
        return box, single  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class FirstMark:
    """The graphics conditions of a page's first visible mark."""

    paint: int | None
    fill: bool
    known: bool
    single_rect: bool
    ctm: Matrix
    rect: tuple[float, float, float, float]
    clips: tuple[tuple[Matrix, FloatBox], ...]
    clipped: bool
    transparent: bool
    optional: bool
    grouped: bool


@dataclass(frozen=True, slots=True)
class Mark:
    """One visible paint or image and its bounds in default user space."""

    paint: int | None
    kind: str
    bounds: FloatBox | None
    opaque: bool
    glyph: bool


@dataclass(slots=True)
class Marks:
    """The page's first mark and every mark that may cover the page."""

    first: FirstMark | None = None
    marks: list[Mark] = field(default_factory=list)
    text_coverage: list[tuple[str, float]] = field(default_factory=list)


def _inside(corners: list[tuple[float, float]], point: tuple[float, float]) -> bool:
    first = (corners[1][0] - corners[0][0], corners[1][1] - corners[0][1])
    second = (corners[3][0] - corners[0][0], corners[3][1] - corners[0][1])
    if first[0] * second[1] - first[1] * second[0] == 0:
        return False
    signs = []
    for index in range(4):
        start, end = corners[index], corners[(index + 1) % 4]
        edge_x, edge_y = end[0] - start[0], end[1] - start[1]
        # Finite corners with nonzero area give every edge a nonzero finite length.
        length = math.hypot(edge_x, edge_y)
        signs.append((edge_x * (point[1] - start[1]) - edge_y * (point[0] - start[0])) / length)
    # The quadrilateral is a parallelogram, so one orientation holds for every edge.
    return all(value >= -_GAP for value in signs) or all(value <= _GAP for value in signs)


def _rect_contains(matrix: Matrix, rect: FloatBox, box: FloatBox) -> bool:
    x0, y0, x1, y1 = rect
    corners = [transform(matrix, x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    if not finite([value for corner in corners for value in corner]):
        return False
    return all(
        _inside(corners, point)
        for point in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))
    )


def _bounds_contain(bounds: FloatBox, box: FloatBox) -> bool:
    return (
        bounds[0] - _GAP <= box[0]
        and bounds[1] - _GAP <= box[1]
        and bounds[2] + _GAP >= box[2]
        and bounds[3] + _GAP >= box[3]
    )


def _cover_events(
    bounds: list[FloatBox], page: FloatBox
) -> tuple[list[tuple[float, float, float, int]], list[float]]:
    """Return clipped box edges for an independent coverage sweep."""
    events: list[tuple[float, float, float, int]] = []
    y_edges = {page[1], page[3]}
    for x0, y0, x1, y1 in bounds:
        left, bottom = max(x0 - _GAP, page[0]), max(y0 - _GAP, page[1])
        right, top = min(x1 + _GAP, page[2]), min(y1 + _GAP, page[3])
        if left >= right or bottom >= top:
            continue
        events.extend(((left, bottom, top, 1), (right, bottom, top, -1)))
        y_edges.update((bottom, top))
    return sorted(events), sorted(y_edges)


@final
class _SweepCoverage:
    def __init__(self, ys: list[float]) -> None:
        self.ys = ys
        self.positions = {coordinate: index for index, coordinate in enumerate(ys)}
        self.cover_count = [0] * (4 * len(ys))
        self.covered = [False] * (4 * len(ys))

    def add(self, bottom: float, top: float, value: int) -> None:
        self._add(1, (0, len(self.ys) - 1), (self.positions[bottom], self.positions[top]), value)

    def _add(self, node: int, span: tuple[int, int], target: tuple[int, int], value: int) -> None:
        first, last = span
        low, high = target
        if low <= first and last <= high:
            self.cover_count[node] += value
        else:
            middle = (first + last) // 2
            if low < middle:
                self._add(node * 2, (first, middle), target, value)
            if high > middle:
                self._add(node * 2 + 1, (middle, last), target, value)
        self.covered[node] = self.cover_count[node] > 0 or (
            first + 1 < last and self.covered[node * 2] and self.covered[node * 2 + 1]
        )


def _combined_bounds_cover(bounds: list[FloatBox], page: FloatBox) -> bool:
    """Find full-page coverage by the union of clipped mark bounds."""
    events, ys = _cover_events(bounds, page)
    if not events:
        return False
    sweep = _SweepCoverage(ys)

    prior_x = page[0]
    for x, bottom, top, delta in events:
        if x > prior_x and not sweep.covered[1]:
            return False
        sweep.add(bottom, top, delta)
        prior_x = x
    return prior_x >= page[2]


def _proven(first: FirstMark | None, box: FloatBox) -> int | None:
    if first is None or first.paint is None or not first.fill:
        return None
    x, y, width, height = first.rect
    rect = (min(x, x + width), min(y, y + height), max(x, x + width), max(y, y + height))
    if (
        not first.known
        or not first.single_rect
        or first.clipped
        or first.transparent
        or first.optional
        or first.grouped
        or not _rect_contains(first.ctm, rect, box)
        or not all(_rect_contains(matrix, clip, box) for matrix, clip in first.clips)
    ):
        return None
    return first.paint


def _may_hide(mark: Mark, proven: int | None) -> bool:
    """Select visible marks whose coverage can obscure a page background."""
    if mark.glyph or mark.paint == proven:
        return False
    if mark.paint is None:
        return mark.kind == "shading" or mark.opaque
    return mark.kind in _COVERING_KINDS


def classify(marks: Marks, geometry: PageGeometry | None) -> tuple[Classification, int | None]:
    """Classify a page background and return the proven background paint, if any."""
    if geometry is None:
        return "ambiguous", None
    box = tuple(float(value) for value in geometry.crop_box)
    visible: FloatBox = (box[0], box[1], box[2], box[3])
    proven = _proven(marks.first, visible)
    if _text_may_cover(marks.text_coverage, visible):
        return "ambiguous", None
    bounded: list[FloatBox] = []
    for mark in marks.marks:
        if not _may_hide(mark, proven):
            continue
        if mark.bounds is None or _bounds_contain(mark.bounds, visible):
            return "ambiguous", None
        bounded.append(mark.bounds)
    if bounded and _combined_bounds_cover(bounded, visible):
        return "ambiguous", None
    return ("explicit", proven) if proven is not None else ("implicit", None)


def _text_may_cover(coverage: list[tuple[str, float]], visible: FloatBox) -> bool:
    """Report whether a text show lacks a proof of a visible page strip."""
    for axis, extent in coverage:
        dimension = visible[2] - visible[0] if axis == "x" else visible[3] - visible[1]
        if axis == "unknown" or extent >= dimension - _GAP:
            return True
    return False


def check_canvas_group(geometry: PageGeometry, color: tuple[int, int, int]) -> None:
    """Require the page group to composite a canvas of this color unchanged."""
    group = geometry.group
    if group is None:
        return
    space = group.space if group.space_present else "/DeviceRGB"
    if group.knockout:
        raise _fail("a knockout page group cannot contain a canvas")
    if space == "/ICCBased":
        supported = group.components in _ICC_GROUP_COMPONENTS
    else:
        supported = space in _EXACT_GROUP_SPACES or space in _CONVERTING_GROUP_SPACES
    if not supported:
        raise _fail("the page group cannot show the canvas color")
    if space not in _EXACT_GROUP_SPACES and color not in _EXTREME_COLORS:
        raise _fail("the page group cannot show the canvas color exactly")
    gray = space in _GRAY_GROUP_SPACES or (
        space == "/ICCBased" and group.components == _GRAY_ICC_COMPONENTS
    )
    if gray and len(set(color)) != 1:
        raise _fail("the gray page group cannot show a colored canvas")


def _close(actual: PdfObject, expected: Decimal) -> bool:
    return isinstance(actual, (NumberObject, FloatObject)) and math.isclose(
        float(actual), float(expected), rel_tol=_OPERAND_TOLERANCE, abs_tol=_OPERAND_TOLERANCE
    )


def _expected_canvas(
    geometry: PageGeometry, color: tuple[int, int, int], *, tagged: bool
) -> list[tuple[bytes, list[Decimal] | None]]:
    """Return the canvas instructions and their numeric operands; None marks the artifact tag."""
    x0, y0, x1, y1 = geometry.media_box
    body: list[tuple[bytes, list[Decimal] | None]] = [
        (b"rg", [Decimal(channel) / 255 for channel in color]),
        (b"re", [x0, y0, x1 - x0, y1 - y0]),
        (b"f", []),
    ]
    if tagged:
        body = [(b"BMC", None), *body, (b"EMC", [])]
    return [(b"q", []), *body, (b"Q", [])]


def _operands_match(operands: list[PdfObject], values: list[Decimal] | None) -> bool:
    if values is None:
        return (
            len(operands) == 1
            and isinstance(operands[0], NameObject)
            and operands[0] == "/Artifact"
        )
    return len(operands) == len(values) and all(
        _close(actual, value) for actual, value in zip(operands, values, strict=True)
    )


def check_canvas_program(
    content: ContentStream, geometry: PageGeometry, color: tuple[int, int, int], *, tagged: bool
) -> None:
    """Require a canvas to be one isolated MediaBox fill of the expected sRGB color."""
    expected = _expected_canvas(geometry, color, tagged=tagged)
    operations = content.operations
    if [operator for _, operator in operations] != [operator for operator, _ in expected]:
        raise _fail("canvas instructions differ from an isolated background fill")
    for (operands, operator), (_, values) in zip(operations, expected, strict=True):
        if not _operands_match(operands, values):
            raise _fail(f"canvas {operator.decode()} operands differ")
