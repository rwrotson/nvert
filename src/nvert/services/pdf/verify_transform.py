import hashlib
import itertools
import math
import re
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from io import BytesIO
from typing import Final, final

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    ContentStream,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf.blend_syntax import INVERSION_DUALS
from nvert.services.pdf.colors import ColorValue, format_number
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import (
    InspectionError,
    RejectionCode,
    VerificationError,
    parser_errors_as,
)
from nvert.services.pdf.functions import FunctionError, parse_function
from nvert.services.pdf.inline_syntax import (
    WHITESPACE,
    inline_clear_codes,
    read_inline_image,
    read_operand,
    read_word,
    skip_comment,
)
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.lzw import INLINE_MAX_CLEAR_CODES
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    Invert,
    PaintSelector,
    SetColor,
)
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.profiles import SCREEN_TOLERANCE, ScreenTable
from nvert.services.pdf.resolve import SpaceBuilder, has_no_own_color, load_colors, screen_color
from nvert.services.pdf.spaces import (
    CieSpace,
    DeviceFamily,
    DeviceSpace,
    IndexedSpace,
    PatternSpace,
    Space,
    SpaceError,
    channels,
    cie_specs,
    family_name,
    initial_components,
)
from nvert.services.pdf.types import (
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    PageCanvas,
    PageGeometry,
    VerificationReport,
)
from nvert.services.pdf.verify import _verify_content_batch_candidate
from nvert.services.pdf.verify_annotations import check_annotation_revisions
from nvert.services.pdf.verify_background import (
    IDENTITY,
    Classification,
    FirstMark,
    Mark,
    Marks,
    Matrix,
    PathShape,
    box_bounds,
    check_canvas_group,
    check_canvas_program,
    classify,
    compose,
    finite,
    narrow_clip,
    numbers,
    unit_square,
)
from nvert.services.pdf.verify_common import (
    PaintColor,
    expected_color,
    fail,
    stencil_mask,
    target_color,
)
from nvert.services.pdf.verify_images import check_image_revisions, is_image_revision
from nvert.services.pdf.verify_inline import check_inline_images

# pypdf parses reals as floats; comparison allows the plan's six-place target encoding.
_TOLERANCE: Final[float] = 1e-6
_SHADING_PATTERN: Final[int] = 2
_STITCHING_FUNCTION: Final[int] = 3
_CALCULATOR_FUNCTION: Final[int] = 4
_EXPONENTIAL_FUNCTION: Final[int] = 2
_MAX_FUNCTION_DEPTH: Final[int] = 8
_MESH_TYPES: Final[frozenset[int]] = frozenset({4, 5, 6, 7})
_MESH_COORDINATE_VALUES: Final[int] = 4
_NUMBER: Final[re.Pattern[bytes]] = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_COMPONENTS: Final[Mapping[str, int]] = {"DeviceGray": 1, "DeviceRGB": 3, "DeviceCMYK": 4}
_DEVICE_OPERATORS: Final[Mapping[bytes, DeviceFamily]] = {
    b"g": "DeviceGray",
    b"rg": "DeviceRGB",
    b"k": "DeviceCMYK",
}
_COLOR_OPERATORS: Final[frozenset[bytes]] = frozenset(
    {b"g", b"G", b"rg", b"RG", b"k", b"K", b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN"}
)
# Path-painting operators: paint kind, uses fill, uses stroke.
_PATH_PAINTS: Final[Mapping[bytes, tuple[str, bool, bool]]] = {
    **dict.fromkeys((b"S", b"s"), ("path_stroke", False, True)),
    **dict.fromkeys((b"f", b"F", b"f*"), ("path_fill", True, False)),
    **dict.fromkeys((b"B", b"B*", b"b", b"b*"), ("path_fill_stroke", True, True)),
}
_TEXT_SHOWS: Final[frozenset[bytes]] = frozenset({b"Tj", b"TJ", b"'", b'"'})
_PATH_CONSTRUCTION: Final[frozenset[bytes]] = frozenset({b"m", b"l", b"c", b"v", b"y", b"h", b"re"})
_CLIPPING_TEXT_MODE: Final[int] = 4
_FILL_MODES: Final[frozenset[int]] = frozenset({0, 2, 4, 6})
_STROKE_MODES: Final[frozenset[int]] = frozenset({1, 2, 5, 6})
# Nested Form, soft-mask, and glyph executions; deeper content is not verified.
_MAX_DEPTH: Final[int] = 12
_NORMAL_BLENDS: Final[frozenset[str]] = frozenset({"/Normal", "/Compatible"})
_MAX_CODE: Final[int] = 255

type _Operation = tuple[list[PdfObject], bytes]
type _RawColorOp = tuple[bytes, tuple[Decimal | None, ...]]


_BLACK: Final[PaintColor] = PaintColor("DeviceGray", (Decimal(0),), DeviceSpace("DeviceGray"))
# The color of the text that shows a Type 3 glyph, inside the glyph description.
_INHERITED: Final[PaintColor] = PaintColor("Inherited", ())


@final
@dataclass(frozen=True, slots=True)
class _Paint:
    kind: str
    fill: PaintColor | None
    stroke: PaintColor | None
    transfer_function: bool = False


@final
@dataclass(frozen=True, slots=True)
class _Shading:
    ref: ObjectRef
    kind: str
    value: DictionaryObject
    protected: bool = False
    direct_binding: tuple[ObjectRef, str] | None = None
    transfer_function: bool = False


@final
@dataclass(slots=True)
class _State:
    fill: PaintColor = _BLACK
    stroke: PaintColor = _BLACK
    render_mode: int = 0
    # The selected font when it is a Type 3 font.
    font: DictionaryObject | None = None
    font_object: DictionaryObject | None = None
    font_size: float = 0.0
    horizontal_scale: float = 1.0
    # Geometry facts for background classification.
    ctm: Matrix = IDENTITY
    line_width: float = 1.0
    miter_limit: float = 10.0
    stroke_geometry_known: bool = True
    known: bool = True
    clips: tuple[tuple[Matrix, tuple[float, float, float, float]], ...] = ()
    clipped: bool = False
    # Default user space bounds of the clip, when known.
    clip_bounds: tuple[float, float, float, float] | None = None
    fill_alpha: float = 1.0
    soft_mask: bool = False
    # A non-normal blend mode is selected.
    blended: bool = False
    transfer_function: bool = False
    optional: bool = False
    grouped: bool = False

    def copy(self) -> _State:
        return replace(self)


@final
@dataclass(slots=True)
class _GlyphUse:
    """Record which text colors a glyph description paints with."""

    fill: bool = False
    stroke: bool = False
    inherited_transfer_function: bool = False
    bounds_known: bool = True
    bounds: tuple[float, float, float, float] | None = None

    def include(self, bounds: tuple[float, float, float, float] | None) -> None:
        """Add a glyph-local paint bound or mark the bound unprovable."""
        if bounds is None or not finite(bounds):
            self.bounds_known = False
        elif self.bounds is None:
            self.bounds = bounds
        else:
            prior = self.bounds
            self.bounds = (
                min(prior[0], bounds[0]),
                min(prior[1], bounds[1]),
                max(prior[2], bounds[2]),
                max(prior[3], bounds[3]),
            )

    def contained_in(self, box: tuple[float, float, float, float] | None) -> bool:
        """Report whether every glyph-local paint lies inside the declared font box."""
        if box is None or not self.bounds_known:
            return False
        bounds = self.bounds
        return bounds is None or (
            box[0] <= bounds[0]
            and box[1] <= bounds[1]
            and bounds[2] <= box[2]
            and bounds[3] <= box[3]
        )


@final
@dataclass(slots=True)
class _Scope:
    """Describe one executed content stream."""

    resources: DictionaryObject
    glyph: bool = False
    uncolored: bool = False
    # Soft-mask content defines coverage: its streams are compared, not its paints.
    protected: bool = False
    uses: _GlyphUse = field(default_factory=_GlyphUse)
    invocation: int = 0
    path: PathShape = field(default_factory=PathShape)
    pending_clip: bool = False
    text_clip: bool = False
    text_matrix: Matrix = IDENTITY
    text_geometry_known: bool = True
    # Open marked-content sequences; True for optional content.
    marked: list[bool] = field(default_factory=list)

    def optional(self, state: _State) -> bool:
        """Report whether content at this point is optional content."""
        return state.optional or any(self.marked)


def _numbers(
    operands: Sequence[PdfObject], count: int, raw: tuple[Decimal | None, ...] | None
) -> tuple[Decimal, ...]:
    if len(operands) != count or not all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in operands
    ):
        raise fail("color operator has invalid operands")
    if raw is not None:
        if len(raw) != count or any(item is None for item in raw):
            raise fail("raw color operands differ from parsed operations")
        return tuple(item for item in raw if item is not None)
    return tuple(Decimal(str(item)) for item in operands)


def _dictionary(value: object) -> DictionaryObject | None:
    resolved = value.get_object() if isinstance(value, PdfObject) else None
    return resolved if isinstance(resolved, DictionaryObject) else None


def _own_resources(owner: DictionaryObject, inherited: DictionaryObject) -> DictionaryObject:
    resources = _dictionary(resolved_get(owner, "/Resources"))
    return inherited if resources is None else resources


def _resource(resources: DictionaryObject, category: str, name: PdfObject) -> PdfObject | None:
    entries = _dictionary(resolved_get(resources, category))
    if entries is None or not isinstance(name, NameObject):
        return None
    value = resolved_get(entries, name)
    return value if isinstance(value, PdfObject) else None


def _resolved(resolve: Callable[[], Space]) -> Space | SpaceError:
    try:
        return resolve()
    except SpaceError as error:
        return error


def _initial(space: Space | SpaceError) -> PaintColor:
    if isinstance(space, SpaceError):
        return PaintColor("Unresolved", (), space)
    return PaintColor(family_name(space), initial_components(space), space)


def _set_color(  # noqa: PLR0913 - one color operation and its context
    state: _State,
    resources: DictionaryObject,
    operands: list[PdfObject],
    operator: bytes,
    *,
    raw: tuple[Decimal | None, ...] | None,
    spaces: SpaceBuilder,
) -> None:
    stroke = operator[:1].isupper()
    current = state.stroke if stroke else state.fill
    lower = operator.lower()
    if lower in _DEVICE_OPERATORS:
        family = _DEVICE_OPERATORS[lower]
        space = _resolved(lambda: spaces.device(resources, family))
        color = PaintColor(family, _numbers(operands, _COMPONENTS[family], raw), space)
    elif lower == b"cs":
        if len(operands) != 1 or not isinstance(operands[0], NameObject):
            raise fail("color space operator has invalid operands")
        name = operands[0].encode("utf-8", "surrogateescape")
        color = _initial(_resolved(lambda: spaces.named(resources, name)))
    elif isinstance(current.space, PatternSpace):
        color = _pattern_color(current, resources, operands, raw)
    else:
        if current.space is None:
            raise fail("glyph color uses the text color space")
        count = len(operands) if isinstance(current.space, SpaceError) else channels(current.space)
        color = PaintColor(current.family, _numbers(operands, count, raw), current.space)
    if stroke:
        state.stroke = color
    else:
        state.fill = color


def _pattern_color(
    current: PaintColor,
    resources: DictionaryObject,
    operands: list[PdfObject],
    raw: tuple[Decimal | None, ...] | None,
) -> PaintColor:
    """Return the color that scn selects: base components, then a tiling pattern name."""
    if not operands or not isinstance(operands[-1], NameObject):
        raise fail("pattern color has no pattern name")
    entry = _indirect_entry(_dictionary(resolved_get(resources, "/Pattern")), operands[-1])
    space = current.space
    count = channels(space) if isinstance(space, PatternSpace) else 0
    components = _numbers(operands[:-1], count, None if raw is None else raw[:-1])
    return PaintColor("Pattern", components, space, _ref(entry))


def _exact_operands(
    raw_colors: list[_RawColorOp] | None, index: int, operator: bytes
) -> tuple[Decimal | None, ...] | None:
    if raw_colors is None:
        return None
    if index >= len(raw_colors) or raw_colors[index][0] != operator:
        raise fail("raw color operators differ from parsed operations")
    return raw_colors[index][1]


def _type3_font(value: PdfObject | None) -> DictionaryObject | None:
    font = _dictionary(value)
    return font if font is not None and resolved_get(font, "/Subtype") == "/Type3" else None


def _string_bytes(value: PdfObject) -> bytes:
    if isinstance(value, TextStringObject):
        return value.original_bytes
    if isinstance(value, ByteStringObject):
        return bytes(value)
    raise fail("text operand is not a string")


def _shown_codes(operands: list[PdfObject], operator: bytes) -> bytes:
    if operator == b"TJ":
        if len(operands) != 1 or not isinstance(operands[0], ArrayObject):
            raise fail("text array operand is invalid")
        return b"".join(
            _string_bytes(item)
            for item in operands[0]
            if isinstance(item, (TextStringObject, ByteStringObject))
        )
    if not operands:
        raise fail("text operand is missing")
    return _string_bytes(operands[-1])


def _difference_names(font: DictionaryObject) -> dict[int, str]:
    encoding = _dictionary(resolved_get(font, "/Encoding"))
    differences = resolved_get(encoding, "/Differences") if encoding is not None else None
    names: dict[int, str] = {}
    code = -1
    for item in differences if isinstance(differences, ArrayObject) else ():
        if isinstance(item, NumberObject):
            code = int(item)
        elif isinstance(item, NameObject) and 0 <= code <= _MAX_CODE:
            names[code] = str(item)
            code += 1
    return names


def _indirect_entry(dictionary: DictionaryObject | None, key: str) -> IndirectObject:
    entry = dictionary.raw_get(key) if dictionary is not None and key in dictionary else None
    if not isinstance(entry, IndirectObject):
        raise fail("invoked content is not an indirect stream")
    return entry


def _ref(entry: IndirectObject) -> ObjectRef:
    return ObjectRef(entry.idnum, entry.generation)


def _present(dictionary: DictionaryObject, key: str) -> bool:
    value = dictionary.get(key)
    return value is not None and not isinstance(value.get_object(), NullObject)


def _opaque_image(xobject: StreamObject, state: _State) -> bool:
    alpha = resolved_get(xobject, "/SMaskInData")
    in_data = alpha is None or (
        isinstance(alpha, (int, float)) and not isinstance(alpha, bool) and alpha == 0
    )
    return (
        not _present(xobject, "/SMask")
        and not _present(xobject, "/Mask")
        and in_data
        and state.fill_alpha >= 1
        and not state.soft_mask
    )


def _form_state(xobject: StreamObject, scope: _Scope, state: _State) -> _State:
    """Apply a Form's matrix, /BBox clip, and optional and group membership."""
    result = state.copy()
    matrix_value = resolved_get(xobject, "/Matrix")
    matrix = IDENTITY if matrix_value is None else _six(matrix_value)
    box = _four(resolved_get(xobject, "/BBox"))
    ctm = compose(matrix, state.ctm) if matrix is not None else None
    if state.known and ctm is not None and box is not None and finite(ctm):
        bbox = (min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3]))
        result.ctm, result.clips = ctm, (*state.clips, (ctm, bbox))
        result.clip_bounds = narrow_clip(state.clip_bounds, box_bounds(ctm, bbox))
    else:
        result.known = False
    result.optional = scope.optional(state) or _present(xobject, "/OC")
    result.grouped = state.grouped or _dictionary(resolved_get(xobject, "/Group")) is not None
    return result


def _six(value: object) -> Matrix | None:
    resolved = value.get_object() if isinstance(value, PdfObject) else value
    # Array elements may be indirect numbers, which a Form's /Matrix and /BBox allow.
    items = (
        numbers([item.get_object() for item in resolved], 6)
        if isinstance(resolved, ArrayObject)
        else None
    )
    return None if items is None else (items[0], items[1], items[2], items[3], items[4], items[5])


def _four(value: object) -> tuple[float, float, float, float] | None:
    resolved = value.get_object() if isinstance(value, PdfObject) else value
    # Array elements may be indirect numbers, which a Form's /Matrix and /BBox allow.
    items = (
        numbers([item.get_object() for item in resolved], 4)
        if isinstance(resolved, ArrayObject)
        else None
    )
    return None if items is None else (items[0], items[1], items[2], items[3])


_CORE_FONTS: Final[frozenset[str]] = frozenset(
    {
        "/Courier",
        "/Courier-Bold",
        "/Courier-Oblique",
        "/Courier-BoldOblique",
        "/Helvetica",
        "/Helvetica-Bold",
        "/Helvetica-Oblique",
        "/Helvetica-BoldOblique",
        "/Times-Roman",
        "/Times-Bold",
        "/Times-Italic",
        "/Times-BoldItalic",
        "/Symbol",
        "/ZapfDingbats",
    }
)


def _horizontal_font(font: DictionaryObject) -> DictionaryObject | None:
    """Resolve a horizontal CID font to the dictionary holding its metrics."""
    subtype = resolved_get(font, "/Subtype")
    if subtype != "/Type0":
        return font
    encoding = resolved_get(font, "/Encoding")
    descendants = resolved_get(font, "/DescendantFonts")
    if (
        not isinstance(encoding, NameObject)
        or not str(encoding).endswith("-H")
        or not isinstance(descendants, ArrayObject)
        or len(descendants) != 1
    ):
        return None
    return _dictionary(descendants[0])


def _font_geometry(
    font: DictionaryObject,
) -> tuple[tuple[float, float, float, float], Matrix] | None:
    """Return a declared font box and matrix suitable for a conservative proof."""
    subtype = resolved_get(font, "/Subtype")
    resolved_font = _horizontal_font(font)
    if resolved_font is None:
        return None
    descriptor = _dictionary(resolved_get(resolved_font, "/FontDescriptor"))
    box = _four(resolved_get(resolved_font, "/FontBBox")) if subtype == "/Type3" else None
    if box is None and descriptor is not None:
        box = _four(resolved_get(descriptor, "/FontBBox"))
    base = resolved_get(resolved_font, "/BaseFont")
    if box is None and isinstance(base, NameObject) and base in _CORE_FONTS:
        box = (-2000.0, -2000.0, 2000.0, 2000.0)
    font_matrix = (
        _six(resolved_get(resolved_font, "/FontMatrix"))
        if subtype == "/Type3"
        else (0.001, 0.0, 0.0, 0.001, 0.0, 0.0)
    )
    if box is None or font_matrix is None:
        return None
    return box, font_matrix


def _text_coverage(
    scope: _Scope, state: _State, *, glyph_bounds_known: bool = True
) -> tuple[str, float]:
    """Bound a horizontal text run across an axis perpendicular to its advance."""
    if (
        state.font_object is None
        or not glyph_bounds_known
        or state.render_mode in _STROKE_MODES
        or not scope.text_geometry_known
        or not state.known
    ):
        return "unknown", 0.0
    geometry = _font_geometry(state.font_object)
    if geometry is None:
        return "unknown", 0.0
    box, font_matrix = geometry
    scale: Matrix = (state.font_size * state.horizontal_scale, 0.0, 0.0, state.font_size, 0.0, 0.0)
    matrix = compose(compose(compose(font_matrix, scale), scope.text_matrix), state.ctm)
    bounds = box_bounds(matrix, box) if finite(matrix) else None
    if bounds is None or not finite(bounds):
        return "unknown", 0.0
    if matrix[1] == 0 and bounds[3] > bounds[1]:
        return "y", bounds[3] - bounds[1]
    if matrix[0] == 0 and bounds[2] > bounds[0]:
        return "x", bounds[2] - bounds[0]
    return "unknown", 0.0


def _text_stroke_state(
    scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
) -> bool:
    """Track the state needed to bound text or stroked paths."""
    if operator == b"Tm":
        values = numbers(operands, 6)
        if values is None:
            scope.text_geometry_known = False
        else:
            scope.text_matrix = _matrix(values)
    elif operator == b"Tz":
        values = numbers(operands, 1)
        if values is None:
            scope.text_geometry_known = False
        else:
            state.horizontal_scale = values[0] / 100
    elif operator in {b"w", b"M"}:
        values = numbers(operands, 1)
        if values is None or values[0] < (1 if operator == b"M" else 0):
            state.stroke_geometry_known = False
        elif operator == b"w":
            state.line_width = values[0]
        else:
            state.miter_limit = values[0]
    else:
        return False
    return True


def _graphics_stroke_state(state: _State, graphics: DictionaryObject) -> None:
    """Read stroke dimensions supplied by an extended graphics state."""
    for key, minimum in (("/LW", 0.0), ("/ML", 1.0)):
        value = resolved_get(graphics, key)
        if value is None:
            continue
        parsed = numbers([value], 1) if isinstance(value, PdfObject) else None
        if parsed is None or parsed[0] < minimum:
            state.stroke_geometry_known = False
        elif key == "/LW":
            state.line_width = parsed[0]
        else:
            state.miter_limit = parsed[0]


def _geometry(scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes) -> bool:
    """Track geometry state; return True for an operator that only affects it."""
    if operator == b"cm":
        values = numbers(operands, 6)
        ctm = None if values is None else compose(_matrix(values), state.ctm)
        if ctm is not None and finite(ctm):
            state.ctm = ctm
        else:
            state.known = False
    elif _text_stroke_state(scope, state, operands, operator):
        pass
    elif operator in _PATH_CONSTRUCTION:
        scope.path.add(state.ctm, operator, operands)
    elif operator in {b"W", b"W*"}:
        scope.pending_clip = True
    else:
        return _sequence(scope, state, operands, operator)
    return True


def _sequence(scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes) -> bool:
    """Track marked-content and text objects; return True for their operators."""
    if operator in {b"BMC", b"BDC"}:
        tag = operands[0] if operands else None
        scope.marked.append(operator == b"BDC" and isinstance(tag, NameObject) and tag == "/OC")
    elif operator == b"EMC":
        if scope.marked:
            scope.marked.pop()
    elif operator in {b"BT", b"ET"}:
        # Text shown in modes 4 to 7 adds to the clipping path at ET.
        state.clipped = state.clipped or (operator == b"ET" and scope.text_clip)
        scope.text_clip = False
        if operator == b"BT":
            scope.text_matrix = IDENTITY
            scope.text_geometry_known = True
    else:
        return False
    return True


# Recently invoked streams kept parsed; shared Forms usually repeat on consecutive pages.
_PARSED_STREAMS: Final[int] = 64


@final
class _ParsedStreams:
    """Decode and parse each invoked stream once per verification, keeping recent ones."""

    def __init__(self, decoder: IndependentContentDecoder) -> None:
        self._decoder = decoder
        self._streams: OrderedDict[ObjectRef, tuple[list[_Operation], bytes]] = OrderedDict()
        self._raw: OrderedDict[ObjectRef, list[_RawColorOp]] = OrderedDict()

    @staticmethod
    def _remember[T](cache: OrderedDict[ObjectRef, T], ref: ObjectRef, value: T) -> T:
        cache[ref] = value
        if len(cache) > _PARSED_STREAMS:
            cache.popitem(last=False)
        return value

    def operations(self, ref: ObjectRef) -> tuple[list[_Operation], bytes]:
        """Return a stream's parsed operations and decoded bytes."""
        if ref in self._streams:
            self._streams.move_to_end(ref)
            return self._streams[ref]
        decoded = self._decoder.decode_stream(ref)
        content = ContentStream(None, self._decoder.reader)
        content.set_data(decoded)
        return self._remember(self._streams, ref, (content.operations, decoded))

    def raw_colors(self, ref: ObjectRef) -> list[_RawColorOp]:
        """Return a stream's color operators with their exact operands."""
        if ref in self._raw:
            self._raw.move_to_end(ref)
            return self._raw[ref]
        return self._remember(self._raw, ref, _raw_color_ops(self.operations(ref)[1]))


@final
class _PageModel:
    """Model one page and every Form, soft mask, and glyph it executes, without native records."""

    def __init__(
        self,
        decoder: IndependentContentDecoder,
        spaces: SpaceBuilder,
        streams: _ParsedStreams | None = None,
        *,
        exact: bool,
    ) -> None:
        self._decoder = decoder
        self._parsed = streams or _ParsedStreams(decoder)
        self._spaces = spaces
        self._exact = exact
        self.instructions: list[_Operation] = []
        # cs and CS operators whose color space does not resolve in their own resources.
        self.unresolved_spaces = 0
        self.paints: list[_Paint] = []
        self.shadings: list[_Shading] = []
        self.images: set[ObjectRef] = set()
        self.image_transfer_function = False
        self.protected_images: set[ObjectRef] = set()
        self.shading_patterns: set[ObjectRef] = set()
        self.streams: set[ObjectRef] = set()
        self.protected: set[ObjectRef] = set()
        # Indirect ExtGState dictionaries with a /BM entry, by protection role.
        self.blend_states: set[ObjectRef] = set()
        self.protected_blend_states: set[ObjectRef] = set()
        self.direct_blends: set[tuple[ObjectRef, str]] = set()
        self._active: list[ObjectRef] = []
        self._glyphs: dict[tuple[ObjectRef, int, int, bool, bool], _GlyphUse] = {}
        self._masks: set[tuple[ObjectRef, int]] = set()
        self._fonts: list[DictionaryObject] = []
        self._next_invocation = 0
        self.marks = Marks()
        self._black = _BLACK
        self._patterns: set[tuple[ObjectRef, int, bool]] = set()
        # Annotation appearances draw above the page, so they never classify its background.
        self._annotations = False

    def _font_identity(self, font: DictionaryObject) -> int:
        for index, known in enumerate(self._fonts):
            if known is font:
                return index
        self._fonts.append(font)
        return len(self._fonts) - 1

    def run_page(
        self, inventory: DocumentInventory, page_index: int, *, skip_canvas: bool = False
    ) -> None:
        """Model the page Contents and everything they execute, after a planned canvas."""
        reader = self._decoder.reader
        resources = (
            _dictionary(resolved_get(reader.pages[page_index], "/Resources")) or DictionaryObject()
        )
        self.streams.update(inventory.page_contents[page_index].streams)
        operations, decoded = _page_operations(
            reader, self._decoder, page_index, skip_first=skip_canvas
        )
        black = self._initial_black(resources)
        self._black = black
        raw_colors = _raw_color_ops(decoded) if self._exact else None
        self._run(operations, raw_colors, _Scope(resources), _State(black, black))
        self._run_annotations(inventory, page_index)

    def _initial_black(self, resources: DictionaryObject) -> PaintColor:
        return _initial(_resolved(lambda: self._spaces.device(resources, "DeviceGray")))

    def _run_annotations(self, inventory: DocumentInventory, page_index: int) -> None:
        """Model each annotation appearance from the default state over its own resources."""
        reader = self._decoder.reader
        self._annotations = True
        for annotation in inventory.page_annotations[page_index].annotations:
            ref = annotation.ref
            node = _dictionary(IndirectObject(ref.number, ref.generation, reader))
            optional = node is not None and _present(node, "/OC")
            for use in annotation.appearances:
                stream = _dictionary(
                    IndirectObject(use.stream.number, use.stream.generation, reader)
                )
                own = (
                    _dictionary(resolved_get(stream, "/Resources")) if stream is not None else None
                )
                resources = own or DictionaryObject()
                black = self._initial_black(resources)
                self._black = black
                # Marks are not recorded, so the appearance geometry is not modeled.
                initial = _State(black, black, known=False, optional=optional)
                self._enter(use.stream, _Scope(resources), initial)

    def _enter(self, ref: ObjectRef, scope: _Scope, state: _State) -> None:
        if ref in self._active or len(self._active) >= _MAX_DEPTH:
            raise fail("content invocation is recursive or too deep")
        (self.protected if scope.protected else self.streams).add(ref)
        operations, _ = self._parsed.operations(ref)
        raw_colors = self._parsed.raw_colors(ref) if self._exact and not scope.protected else None
        self._next_invocation += 1
        scope.invocation = self._next_invocation
        self._active.append(ref)
        self._run(operations, raw_colors, scope, state)
        self._active.pop()

    def _run(
        self,
        operations: list[_Operation],
        raw_colors: list[_RawColorOp] | None,
        scope: _Scope,
        state: _State,
    ) -> None:
        stack: list[_State] = []
        color_index = 0
        for operands, operator in operations:
            if operator in _COLOR_OPERATORS:
                raw = (
                    None if scope.protected else _exact_operands(raw_colors, color_index, operator)
                )
                self._color(scope, state, (operands, operator), raw)
                color_index += 1
                continue
            if not scope.protected:
                self.instructions.append(
                    ([] if operator == b"INLINE IMAGE" else operands, operator)
                )
            if operator == b"q":
                stack.append(state.copy())
            elif operator == b"Q" and stack:
                state = stack.pop()
            else:
                self._execute(scope, state, operands, operator)
        if raw_colors is not None and color_index != len(raw_colors):
            raise fail("raw color operators differ from parsed operations")

    def _color(
        self,
        scope: _Scope,
        state: _State,
        operation: _Operation,
        raw: tuple[Decimal | None, ...] | None,
    ) -> None:
        if scope.protected:
            return
        if scope.uncolored:
            raise fail("uncolored glyph sets a color")
        operands, operator = operation
        _set_color(state, scope.resources, operands, operator, raw=raw, spaces=self._spaces)
        if operator.lower() == b"cs":
            current = state.stroke if operator == b"CS" else state.fill
            self.unresolved_spaces += isinstance(current.space, SpaceError)

    def _execute(
        self, scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
    ) -> None:
        if _geometry(scope, state, operands, operator) or self._paint(scope, state, operator):
            return
        if operator == b"Tr" and len(operands) == 1 and isinstance(operands[0], NumberObject):
            state.render_mode = int(operands[0])
        elif operator == b"Tf" and operands:
            state.font_object = _dictionary(_resource(scope.resources, "/Font", operands[0]))
            state.font = _type3_font(state.font_object)
            size = numbers(operands[1:], 1)
            state.font_size = size[0] if size is not None else 0.0
        elif operator == b"gs" and len(operands) == 1:
            self._graphics_state(scope, state, operands[0])
        elif operator == b"d1" and scope.glyph:
            scope.uncolored = True
        elif operator == b"Do":
            self._xobject(scope, state, operands)
        elif operator == b"INLINE IMAGE":
            self._inline_image(scope, state, operands)
        else:
            self._show_or_shade(scope, state, operands, operator)

    def _inline_image(self, scope: _Scope, state: _State, operands: object) -> None:
        settings = operands.get("settings") if isinstance(operands, dict) else None
        mask = (
            resolved_get(settings, "/IM", resolved_get(settings, "/ImageMask"))
            if isinstance(settings, DictionaryObject)
            else None
        )
        stencil = isinstance(mask, BooleanObject) and mask.value
        # A stencil paints with the inherited fill color, so an uncolored glyph may hold one.
        if scope.uncolored and not stencil:
            raise fail("image inside an uncolored glyph")
        if not scope.protected:
            square = unit_square(state.ctm) if state.known else None
            if stencil:
                self._add(scope, state, "stencil_mask", state.fill, None, bounds=square)
            else:
                self.image_transfer_function |= state.transfer_function
                self._mark(
                    scope,
                    state,
                    None,
                    "image",
                    square,
                    opaque=state.fill_alpha >= 1 and not state.soft_mask,
                )

    def _show_or_shade(
        self, scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
    ) -> None:
        if operator == b"sh" and len(operands) == 1 and isinstance(operands[0], NameObject):
            self._shade(scope, state, operands[0])
        elif operator in _TEXT_SHOWS:
            self._show(scope, state, operands, operator)

    def _shade(self, scope: _Scope, state: _State, name: NameObject) -> None:
        resources = _dictionary(resolved_get(scope.resources, "/Shading"))
        entry = resources.raw_get(name) if resources is not None and name in resources else None
        shading = _dictionary(entry)
        if shading is None:
            raise fail("shading resource is invalid")
        if not isinstance(entry, (IndirectObject, DictionaryObject)):
            raise fail("shading resource is invalid")
        identity = _ref(entry) if isinstance(entry, IndirectObject) else ObjectRef(0, 0)
        resource_ref = getattr(scope.resources, "indirect_reference", None)
        binding = (
            (ObjectRef(resource_ref.idnum, resource_ref.generation), str(name))
            if identity.number == 0 and isinstance(resource_ref, IndirectObject)
            else (self._active[-1], str(name))
            if identity.number == 0 and self._active
            else None
        )
        self.shadings.append(
            _Shading(
                identity, "shading", shading, scope.protected, binding, state.transfer_function
            )
        )
        # Soft-mask shadings only define coverage: they end the first-mark search like the
        # native candidate but never hide the page.
        kind = "mask_shading" if scope.protected else "shading"
        self._mark(scope, state, None, kind, state.clip_bounds)

    def _paint(self, scope: _Scope, state: _State, operator: bytes) -> bool:
        """End a path with a painting or no-op operator; return False for other operators."""
        if operator in _PATH_PAINTS:
            kind, fill, stroke = _PATH_PAINTS[operator]
            bounds, single = scope.path.close(known=state.known)
            if stroke:
                radius = state.line_width * max(math.sqrt(2.0), state.miter_limit) / 2
                dx = radius * math.hypot(state.ctm[0], state.ctm[2])
                dy = radius * math.hypot(state.ctm[1], state.ctm[3])
                if (
                    bounds is None
                    or not state.stroke_geometry_known
                    or state.line_width <= 0
                    or not finite((dx, dy))
                ):
                    bounds = None
                else:
                    bounds = (
                        bounds[0] - dx,
                        bounds[1] - dy,
                        bounds[2] + dx,
                        bounds[3] + dy,
                    )
            paint = (state.fill if fill else None, state.stroke if stroke else None)
            self._add(scope, state, kind, *paint, bounds=bounds, single=single)
        elif operator == b"n":
            bounds, _ = scope.path.close(known=state.known)
        else:
            return False
        self._apply_clip(scope, state, bounds)
        return True

    @staticmethod
    def _apply_clip(
        scope: _Scope, state: _State, bounds: tuple[float, float, float, float] | None
    ) -> None:
        if scope.pending_clip:
            state.clipped = True
            state.clip_bounds = narrow_clip(state.clip_bounds, bounds)
        scope.pending_clip = False

    def _mark(  # noqa: PLR0913 - one visible mark and its geometry
        self,
        scope: _Scope,
        state: _State,
        paint: int | None,
        kind: str,
        bounds: tuple[float, float, float, float] | None,
        *,
        single: bool = False,
        opaque: bool = False,
        pattern: bool = False,
    ) -> None:
        if self._annotations:
            return
        if scope.glyph and not scope.protected:
            scope.uses.include(bounds)
        self.marks.marks.append(Mark(paint, kind, bounds, opaque, scope.glyph))
        if self.marks.first is not None:
            return
        fill = paint is not None and kind == "path_fill" and not scope.glyph and not pattern
        self.marks.first = FirstMark(
            paint=paint if fill else None,
            fill=fill,
            known=state.known and not scope.glyph,
            single_rect=fill and single,
            ctm=state.ctm,
            rect=scope.path.rect,
            clips=state.clips,
            clipped=state.clipped,
            # A blended fill composites with the viewer canvas, so it cannot replace it.
            transparent=state.fill_alpha < 1 or state.soft_mask or state.blended,
            optional=scope.optional(state),
            grouped=state.grouped,
        )

    def _add(  # noqa: PLR0913 - a paint, its colors, and its geometry
        self,
        scope: _Scope,
        state: _State,
        kind: str,
        fill: PaintColor | None,
        stroke: PaintColor | None,
        *,
        bounds: tuple[float, float, float, float] | None = None,
        single: bool = False,
    ) -> None:
        """Record a paint, then run the tiling patterns its colors use."""
        self._record(scope, state, kind, (fill, stroke), bounds=bounds, single=single)
        for color in (fill, stroke):
            if color is not None and color.family == "Pattern":
                self._pattern(scope, state, color, kind)

    def _pattern(self, scope: _Scope, state: _State, color: PaintColor, kind: str) -> None:
        """Run a pattern cell once per invocation, like the native interpreter."""
        if color.pattern is None:
            raise fail("a paint uses no pattern")
        if scope.glyph:
            raise fail("pattern inside a Type 3 glyph")
        reader = self._decoder.reader
        reference = IndirectObject(color.pattern.number, color.pattern.generation, reader)
        cell = _dictionary(reference) or DictionaryObject()
        if resolved_get(cell, "/PatternType") == _SHADING_PATTERN:
            shading_ref = cell.raw_get("/Shading")
            # A direct shading is identified, and revised, through its pattern.
            identity = color.pattern
            if isinstance(shading_ref, IndirectObject):
                identity = _ref(shading_ref)
            elif not isinstance(shading_ref, DictionaryObject) or isinstance(
                shading_ref, StreamObject
            ):
                raise fail("pattern shading is not indirect")
            shading = _dictionary(shading_ref)
            if shading is None:
                raise fail("pattern shading is invalid")
            self.shadings.append(
                _Shading(
                    identity,
                    kind,
                    shading,
                    scope.protected,
                    transfer_function=state.transfer_function,
                )
            )
            self.shading_patterns.add(color.pattern)
            return
        key = (color.pattern, scope.invocation, state.transfer_function)
        if key in self._patterns or color.pattern in self._active:
            return
        self._patterns.add(key)
        colored = color.space == PatternSpace()
        cell_scope = _Scope(
            _own_resources(cell, scope.resources), protected=scope.protected or not colored
        )
        initial = _State(
            self._black,
            self._black,
            known=False,
            optional=scope.optional(state),
            transfer_function=state.transfer_function,
        )
        self._enter(color.pattern, cell_scope, initial)

    def _record(  # noqa: PLR0913 - a paint, its colors, and its geometry
        self,
        scope: _Scope,
        state: _State,
        kind: str,
        colors: tuple[PaintColor | None, PaintColor | None],
        *,
        bounds: tuple[float, float, float, float] | None,
        single: bool,
    ) -> None:
        """Record a paint; a glyph's channels that use the text colors belong to the text."""
        fill, stroke = colors
        if scope.glyph and not scope.protected:
            scope.uses.include(bounds)
        if fill == _INHERITED:
            scope.uses.fill = True
            scope.uses.inherited_transfer_function |= state.transfer_function
            fill = None
        if stroke == _INHERITED:
            scope.uses.stroke = True
            scope.uses.inherited_transfer_function |= state.transfer_function
            stroke = None
        if scope.protected or (fill is None and stroke is None):
            return
        self.paints.append(
            _Paint("text" if scope.glyph else kind, fill, stroke, state.transfer_function)
        )
        # A pattern fill covers like a fill but is never a provable solid background.
        pattern = fill is not None and fill.family == "Pattern"
        self._mark(scope, state, len(self.paints) - 1, kind, bounds, single=single, pattern=pattern)

    def _graphics_state(self, scope: _Scope, state: _State, name: PdfObject) -> None:
        graphics = _dictionary(_resource(scope.resources, "/ExtGState", name))
        if graphics is None:
            raise fail("missing graphics state")
        self._blend_state(scope, graphics, name)
        _apply_transparency(state, graphics)
        _graphics_stroke_state(state, graphics)
        newer = resolved_get(graphics, "/TR2")
        if newer is not None and not isinstance(newer, NullObject):
            state.transfer_function = newer not in ("/Identity", "/Default")
        else:
            legacy = resolved_get(graphics, "/TR")
            if legacy is not None and not isinstance(legacy, NullObject):
                state.transfer_function = legacy != "/Identity"
        font = resolved_get(graphics, "/Font")
        if isinstance(font, ArrayObject) and font:
            state.font_object = _dictionary(font[0])
            state.font = _type3_font(font[0])
            size = numbers(font[1:2], 1)
            state.font_size = size[0] if size is not None else 0.0
        mask = _dictionary(resolved_get(graphics, "/SMask"))
        if mask is None:
            return
        if scope.glyph:
            raise fail("soft mask inside a Type 3 glyph")
        entry = _indirect_entry(mask, "/G")
        ref = _ref(entry)
        key = (ref, scope.invocation)
        if self._mask_seen(key):
            return
        self._masks.add(key)
        group = _dictionary(entry) or DictionaryObject()
        resources = _own_resources(group, scope.resources)
        self._enter(ref, _Scope(resources, protected=True), _State())

    def _mask_seen(self, key: tuple[ObjectRef, int]) -> bool:
        if key[0] in self._active:
            raise fail("recursive soft-mask invocation")
        return key in self._masks

    def _blend_state(self, scope: _Scope, graphics: DictionaryObject, name: PdfObject) -> None:
        if "/BM" not in graphics:
            return
        states = _dictionary(resolved_get(scope.resources, "/ExtGState"))
        entry = states.raw_get(name) if states is not None and name in states else None
        if isinstance(entry, IndirectObject):
            roles = self.protected_blend_states if scope.protected else self.blend_states
            roles.add(_ref(entry))
        elif isinstance(entry, DictionaryObject) and not scope.protected and self._active:
            self.direct_blends.add((self._active[-1], str(name)))

    def _xobject(self, scope: _Scope, state: _State, operands: list[PdfObject]) -> None:
        if len(operands) != 1 or not isinstance(operands[0], NameObject):
            raise fail("XObject operand is invalid")
        entry = _indirect_entry(_dictionary(resolved_get(scope.resources, "/XObject")), operands[0])
        xobject = entry.get_object()
        if not isinstance(xobject, StreamObject):
            raise fail("XObject is not a stream")
        if resolved_get(xobject, "/Subtype") == "/Image":
            (self.protected_images if scope.protected else self.images).add(_ref(entry))
            square = unit_square(state.ctm) if state.known else None
            if stencil_mask(xobject):
                self._add(scope, state, "stencil_mask", state.fill, None, bounds=square)
            elif scope.uncolored:
                raise fail("image in an uncolored glyph")
            elif not scope.protected:
                self.image_transfer_function |= state.transfer_function
                opaque = _opaque_image(xobject, state)
                self._mark(scope, state, None, "image", square, opaque=opaque)
            return
        if resolved_get(xobject, "/Subtype") != "/Form" or scope.glyph:
            raise fail("unsupported XObject invocation")
        resources = _own_resources(xobject, scope.resources)
        form_scope = _Scope(resources, protected=scope.protected)
        self._enter(_ref(entry), form_scope, _form_state(xobject, scope, state))

    def _show(
        self, scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
    ) -> None:
        if scope.glyph:
            raise fail("text inside a Type 3 glyph")
        codes = _shown_codes(operands, operator)
        if not codes:
            return
        if state.render_mode >= _CLIPPING_TEXT_MODE:
            scope.text_clip = True
        if state.font is None:
            if state.render_mode not in {3, 7} and not scope.protected and not self._annotations:
                self.marks.text_coverage.append(_text_coverage(scope, state))
            mode = state.render_mode
            fill = state.fill if mode in _FILL_MODES else None
            stroke = state.stroke if mode in _STROKE_MODES else None
            self._add(scope, state, "text", fill, stroke)
            return
        self._show_type3(scope, state, state.font, codes)

    def _show_type3(
        self, scope: _Scope, state: _State, font: DictionaryObject, codes: bytes
    ) -> None:
        """Record Type 3 text after checking each glyph's local paint bounds."""
        if state.render_mode != 0:
            raise fail("Type 3 text uses an unqualified rendering mode")
        uses = _GlyphUse()
        box = _four(resolved_get(font, "/FontBBox"))
        glyph_bounds_known = box is not None
        glyph_paints = False
        for code in dict.fromkeys(codes):
            glyph = self._glyph(scope, font, code, transfer_function=state.transfer_function)
            glyph_paints = glyph_paints or glyph.bounds is not None or not glyph.bounds_known
            uses.fill = uses.fill or glyph.fill
            uses.stroke = uses.stroke or glyph.stroke
            uses.inherited_transfer_function |= glyph.inherited_transfer_function
            glyph_bounds_known = glyph_bounds_known and glyph.contained_in(box)
        if glyph_paints and not scope.protected and not self._annotations:
            self.marks.text_coverage.append(
                _text_coverage(scope, state, glyph_bounds_known=glyph_bounds_known)
            )
        self._add(
            scope,
            replace(state, transfer_function=uses.inherited_transfer_function),
            "text",
            state.fill if uses.fill else None,
            state.stroke if uses.stroke else None,
        )

    def _glyph(
        self, scope: _Scope, font: DictionaryObject, code: int, *, transfer_function: bool
    ) -> _GlyphUse:
        name = _difference_names(font).get(code)
        if name is None:
            raise fail("Type 3 code has no glyph name")
        entry = _indirect_entry(_dictionary(resolved_get(font, "/CharProcs")), name)
        key = (
            _ref(entry),
            scope.invocation,
            self._font_identity(font),
            scope.protected,
            transfer_function,
        )
        if key not in self._glyphs:
            resources = _own_resources(font, scope.resources)
            glyph = _Scope(resources, glyph=True, protected=scope.protected)
            self._enter(
                key[0], glyph, _State(_INHERITED, _INHERITED, transfer_function=transfer_function)
            )
            self._glyphs[key] = glyph.uses
        return self._glyphs[key]


def _same_color(actual: PaintColor | None, expected: PaintColor | None, tolerance: float) -> bool:
    if actual is None or expected is None:
        return actual is expected
    same_space = (_space_key(actual.space), actual.pattern) == (
        _space_key(expected.space),
        expected.pattern,
    )
    return (
        actual.family == expected.family
        and same_space
        and all(
            abs(float(a) - float(b)) <= tolerance
            for a, b in zip(actual.components, expected.components, strict=True)
        )
    )


def _space_key(space: Space | SpaceError | None) -> object:
    """Return a key under which equal spaces of the original and candidate compare equal."""
    if isinstance(space, SpaceError):
        return ("error", str(space))
    if space is None or isinstance(space, (DeviceSpace, CieSpace, PatternSpace)):
        return space
    if isinstance(space, IndexedSpace):
        return ("Indexed", space.base, space.hival, space.lookup)
    # Resource objects are byte-verified, so the tint transform needs no comparison here.
    return (space.family, space.channels, space.alternate, space.function is None)


def _converted(color: PaintColor | None) -> bool:
    return (
        color is not None
        and color.space is not None
        and not isinstance(color.space, SpaceError)
        and bool(cie_specs(color.space))
    )


@final
class _Screens:
    """Map colors of the original and candidate to equivalent screen colors."""

    def __init__(self, tables: tuple[ScreenTable, ScreenTable]) -> None:
        self._tables = tables

    @classmethod
    def create(cls, policy: InspectionPolicy) -> _Screens:
        """Create color conversion tables for both sides of a document."""
        return cls((ScreenTable(policy), ScreenTable(policy)))

    def load_page(
        self,
        spaces: tuple[SpaceBuilder, SpaceBuilder],
        models: tuple[_PageModel, _PageModel],
        canvas: tuple[DeviceSpace, tuple[Decimal, ...]] | None = None,
    ) -> None:
        """Load the colors used by one page before comparing its paints."""
        for side_index, (builder, model) in enumerate(zip(spaces, models, strict=True)):
            colors = (
                (color.space, color.components)
                for paint in model.paints
                for color in (paint.fill, paint.stroke)
                if color is not None
                and color.space is not None
                and not isinstance(color.space, SpaceError)
            )
            load_colors(self._tables[side_index], builder, colors)
        if canvas is not None:
            load_colors(self._tables[1], spaces[1], (canvas,))

    def screen(self, color: PaintColor, side: int) -> PaintColor:
        """Return the equivalent screen color of a resolved color."""
        if color.space is None or isinstance(color.space, SpaceError):
            raise fail("a selected color has no resolved color space")
        try:
            value = screen_color(self._tables[side], color.space, color.components)
        except SpaceError as error:
            raise fail(str(error)) from error
        if value is None:
            raise fail("a selected color has no screen color")
        return PaintColor(value.family, value.components)


def _matrix(values: tuple[float, ...]) -> Matrix:
    return (values[0], values[1], values[2], values[3], values[4], values[5])


def _page_operations(
    reader: PdfReader, decoder: IndependentContentDecoder, page_index: int, *, skip_first: bool
) -> tuple[list[_Operation], bytes]:
    content = ContentStream(None, reader)
    streams = decoder.decode_page(page_index)
    decoded = b"\n".join(streams[1:] if skip_first else streams)
    content.set_data(decoded)
    return content.operations, decoded


def _raw_color_ops(decoded: bytes) -> list[_RawColorOp]:
    """Read exact numeric operands while pypdf independently parses the instructions."""
    stream = BytesIO(decoded)
    operands: list[Decimal | None] = []
    colors: list[_RawColorOp] = []
    while token := stream.read(1):
        if token[0] in WHITESPACE:
            continue
        if token == b"%":
            skip_comment(stream)
            continue
        if token.isalpha() or token in (b"'", b'"'):
            start = stream.tell() - 1
            operator = read_word(stream, token)
            if operator == b"BI":
                try:
                    read_inline_image(stream, start, max_lzw_clear_codes=INLINE_MAX_CLEAR_CODES)
                except ValueError as error:
                    raise fail(str(error)) from error
                operands.clear()
                continue
            if operator in _COLOR_OPERATORS:
                colors.append((operator, tuple(operands)))
            operands.clear()
            continue
        stream.seek(-1, 1)
        operands.append(_exact_number(stream))
    return colors


def _exact_number(stream: BytesIO) -> Decimal | None:
    """Read one operand and return its exact value when it is a number."""
    start = stream.tell()
    try:
        read_operand(stream)
    except ValueError as error:
        raise fail(str(error)) from error
    raw = stream.getvalue()[start : stream.tell()]
    return Decimal(raw.decode("ascii")) if _NUMBER.fullmatch(raw) else None


def _check_structure(original: _PageModel, candidate: _PageModel) -> None:
    """Require equal non-color instructions and no new unresolvable color space names."""
    if candidate.instructions != original.instructions:
        raise fail("non-color instructions differ")
    if candidate.unresolved_spaces > original.unresolved_spaces:
        raise fail("an edited color space name does not resolve")


def _check_transfer_function(*, selected: bool, active: bool, paint: str) -> None:
    if selected and active:
        raise fail(f"a selected {paint} uses an unsupported transfer function")


def _compare_page(
    models: tuple[_PageModel, _PageModel],
    plan: TransformPlan,
    background: int | None,
    screens: _Screens,
    *,
    selected: bool = True,
) -> None:
    """Compare paints; the background operation changes only the proven background paint."""
    original, candidate = models
    _check_structure(original, candidate)
    operation = plan.operation
    # Revised resources, such as clones or glyph descriptions, can still change the paint uses.
    if len(original.paints) != len(candidate.paints):
        raise fail("paint uses differ")
    for index, (before, after) in enumerate(zip(original.paints, candidate.paints, strict=True)):
        # Unselected paints keep their exact color, so they need no screen conversion.
        kept = (
            not selected or index != background
            if isinstance(operation, Background)
            else not selected or not plan.selector.selects(before.kind)
        )
        _check_transfer_function(
            selected=not kept,
            active=before.transfer_function or after.transfer_function,
            paint="paint",
        )
        for raw_source, raw_actual in ((before.fill, after.fill), (before.stroke, after.stroke)):
            if raw_source is not None and raw_source.pattern in original.shading_patterns:
                if raw_source != raw_actual:
                    raise fail("shading pattern selection changed")
                continue
            # A Separation or DeviceN color that names only None paints nothing to change.
            nothing = (
                raw_source is not None
                and raw_source.space is not None
                and not isinstance(raw_source.space, SpaceError)
                and has_no_own_color(raw_source.space)
            )
            if raw_source is None or kept or nothing:
                expected, actual, tolerance = raw_source, raw_actual, _TOLERANCE
            else:
                source = screens.screen(raw_source, 0)
                expected = (
                    target_color(source, operation.color)
                    if isinstance(operation, Background)
                    else expected_color(source, operation)
                )
                actual = screens.screen(raw_actual, 1) if raw_actual is not None else None
                converted = _converted(raw_source) or _converted(raw_actual)
                tolerance = float(SCREEN_TOLERANCE) if converted else _TOLERANCE
            if not _same_color(actual, expected, tolerance):
                raise fail("paint color differs from the requested operation")


def _shading_refs(shading: _Shading) -> set[ObjectRef]:
    """Collect the shading and indirect functions whose revisions affect this use."""
    refs = {shading.ref}
    pending = [shading.value.raw_get("/Function") if "/Function" in shading.value else None]
    seen: set[ObjectRef] = set()
    while pending:
        value = pending.pop()
        if isinstance(value, IndirectObject):
            ref = _ref(value)
            if ref in seen:
                continue
            seen.add(ref)
            refs.add(ref)
            value = value.get_object()
        if isinstance(value, ArrayObject):
            pending.extend(value)
        elif (
            isinstance(value, DictionaryObject)
            and resolved_get(value, "/FunctionType") == _STITCHING_FUNCTION
        ):
            pending.append(resolved_get(value, "/Functions"))
    return refs


def _function_values(
    shading: _Shading, decoder: IndependentContentDecoder, inputs: tuple[float, ...]
) -> tuple[float, ...]:
    """Evaluate a shading's functions with this reader's decoded stream bytes."""
    entry = resolved_get(shading.value, "/Function")
    if not isinstance(entry, PdfObject):
        raise fail("shading has no function")

    def read(stream: StreamObject) -> bytes:
        ref = stream.indirect_reference
        if ref is None:
            raise fail("function stream is not indirect")
        return decoder.decode_stream(ObjectRef(ref.idnum, ref.generation))

    try:
        functions = entry if isinstance(entry, ArrayObject) else [entry]
        return tuple(value for item in functions for value in parse_function(item, read)(inputs))
    except FunctionError as error:
        raise fail(str(error)) from error


def _check_shading_background(
    first: DictionaryObject,
    second: DictionaryObject,
    target: tuple[Decimal, ...] | None,
) -> None:
    original = resolved_get(first, "/Background")
    if original is None:
        return
    updated = resolved_get(second, "/Background")
    count = 1 if resolved_get(first, "/ColorSpace") == "/DeviceGray" else 3
    old_values = _shading_numbers(original, count, "shading background")
    new_values = _shading_numbers(updated, count, "shading background")
    for index, (old, new) in enumerate(zip(old_values, new_values, strict=True)):
        expected = 1 - old if target is None else float(target[index])
        if abs(new - expected) > _TOLERANCE:
            raise fail("shading background differs")


def _shading_numbers(value: object, count: int, label: str) -> tuple[float, ...]:
    if not isinstance(value, ArrayObject) or len(value) != count:
        raise fail(f"{label} differs")
    try:
        numbers = tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError) as error:
        raise fail(f"{label} is invalid") from error
    if not all(math.isfinite(item) for item in numbers):
        raise fail(f"{label} is invalid")
    return numbers


def _check_mesh_decode(
    before: _Shading,
    after: _Shading,
    target: tuple[Decimal, ...] | None,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    if decoders[0].decode_stream(before.ref) != decoders[1].decode_stream(after.ref):
        raise fail("mesh packed data changed")
    original = resolved_get(before.value, "/Decode")
    updated = resolved_get(after.value, "/Decode")
    channels = 1 if resolved_get(before.value, "/ColorSpace") == "/DeviceGray" else 3
    count = _MESH_COORDINATE_VALUES + (
        2 if resolved_get(before.value, "/Function") is not None else 2 * channels
    )
    old_values = _shading_numbers(original, count, "mesh Decode")
    new_values = _shading_numbers(updated, count, "mesh Decode")
    for index, (old, new) in enumerate(zip(old_values, new_values, strict=True)):
        expected = old
        if resolved_get(before.value, "/Function") is None and index >= _MESH_COORDINATE_VALUES:
            channel = (index - _MESH_COORDINATE_VALUES) // 2
            expected = 1 - expected if target is None else float(target[channel])
        if abs(new - expected) > _TOLERANCE:
            raise fail("mesh color Decode differs")


def _check_shading_function(
    before: _Shading,
    after: _Shading,
    channels: int,
    target: tuple[Decimal, ...] | None,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    original = resolved_get(before.value, "/Function")
    if not isinstance(original, PdfObject):
        return
    function = original[0] if isinstance(original, ArrayObject) else original

    def read(stream: StreamObject) -> bytes:
        ref = stream.indirect_reference
        if ref is None:
            raise fail("function stream is not indirect")
        return decoders[0].decode_stream(ObjectRef(ref.idnum, ref.generation))

    parsed = parse_function(function, read)
    values = [(low, (low + high) / 2, high) for low, high in parsed.domain]
    for inputs in itertools.product(*values):
        old = _function_values(before, decoders[0], inputs)
        new = _function_values(after, decoders[1], inputs)
        if len(old) != channels or len(new) != channels:
            raise fail("shading function output count differs")
        for index, (source, actual) in enumerate(zip(old, new, strict=True)):
            expected = 1 - min(max(source, 0), 1) if target is None else float(target[index])
            if abs(actual - expected) > _TOLERANCE:
                raise fail("shading function color differs")


def _same_raw_entry(first: PdfObject, second: PdfObject) -> bool:
    if isinstance(first, IndirectObject) or isinstance(second, IndirectObject):
        return (
            isinstance(first, IndirectObject)
            and isinstance(second, IndirectObject)
            and (first.idnum, first.generation) == (second.idnum, second.generation)
        )
    if isinstance(first, ArrayObject) or isinstance(second, ArrayObject):
        return (
            isinstance(first, ArrayObject)
            and isinstance(second, ArrayObject)
            and len(first) == len(second)
            and all(_same_raw_entry(old, new) for old, new in zip(first, second, strict=True))
        )
    if isinstance(first, DictionaryObject) or isinstance(second, DictionaryObject):
        return (
            isinstance(first, DictionaryObject)
            and isinstance(second, DictionaryObject)
            and set(first) == set(second)
            and all(_same_raw_entry(first.raw_get(key), second.raw_get(key)) for key in first)
        )
    return first == second


def _function_array(value: object, count: int) -> tuple[float, ...]:
    if not isinstance(value, ArrayObject) or len(value) != count:
        raise fail("shading function numeric array differs")
    try:
        return tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError) as error:
        raise fail("shading function numeric array is invalid") from error


def _check_mapped_values(
    old: tuple[float, ...],
    new: tuple[float, ...],
    target: tuple[Decimal, ...] | None,
    *,
    pairs: bool = False,
    range_values: bool = False,
) -> None:
    for index, (source, actual) in enumerate(zip(old, new, strict=True)):
        if target is not None:
            channel = index // 2 if pairs or range_values else index
            expected = float(target[channel])
        elif range_values:
            other = index + 1 if index % 2 == 0 else index - 1
            expected = 1 - old[other]
        else:
            expected = 1 - source
        if abs(actual - expected) > _TOLERANCE:
            raise fail("shading function entries are not an affine rewrite")


def _check_function_range(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
) -> None:
    original = resolved_get(first, "/Range")
    if original is None:
        if resolved_get(second, "/Range") is not None:
            raise fail("shading function gained a range")
        return
    old = _function_array(original, 2 * channels)
    new = _function_array(resolved_get(second, "/Range"), 2 * channels)
    _check_mapped_values(old, new, target, range_values=True)


def _check_function_shape(first: DictionaryObject, second: DictionaryObject, kind: int) -> None:
    allowed = {
        0: {"/Decode", "/Range"},
        _EXPONENTIAL_FUNCTION: {"/C0", "/C1", "/Range"},
        # Stitching children are compared one by one; direct ones may be written inline.
        _STITCHING_FUNCTION: {"/Range", "/Functions"},
        _CALCULATOR_FUNCTION: {"/Range"},
    }.get(kind)
    if allowed is None:
        raise fail("unsupported shading function type")
    if isinstance(first, StreamObject):
        allowed.update({"/Length", "/Filter", "/DecodeParms"})
    if set(first) - allowed != set(second) - allowed or any(
        not _same_raw_entry(first.raw_get(key), second.raw_get(key))
        for key in first
        if key not in allowed
    ):
        raise fail("shading function structure differs")


def _check_sampled_function(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
) -> None:
    original_decode = resolved_get(first, "/Decode", resolved_get(first, "/Range"))
    old = _function_array(original_decode, 2 * channels)
    new = _function_array(resolved_get(second, "/Decode"), 2 * channels)
    _check_mapped_values(old, new, target, pairs=True)


def _check_exponential_function(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
) -> None:
    for name, default in (("/C0", 0), ("/C1", 1)):
        original = first.get(name, ArrayObject([default] * channels))
        old = _function_array(original, channels)
        new = _function_array(second.get(name), channels)
        _check_mapped_values(old, new, target)


def _check_stitching_children(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
    depth: int,
) -> None:
    children = resolved_get(first, "/Functions")
    updated = resolved_get(second, "/Functions")
    children = children.get_object() if isinstance(children, IndirectObject) else children
    updated = updated.get_object() if isinstance(updated, IndirectObject) else updated
    if (
        not isinstance(children, ArrayObject)
        or not isinstance(updated, ArrayObject)
        or len(children) != len(updated)
    ):
        raise fail("stitching function children differ")
    for old, new in zip(children, updated, strict=True):
        _check_function_structure(old, new, channels, target, (depth + 1, False))


def _function_pair(
    first: PdfObject, second: PdfObject, *, allow_direct_copy: bool
) -> tuple[DictionaryObject, DictionaryObject, int]:
    if (
        (isinstance(first, IndirectObject) or isinstance(second, IndirectObject))
        and not _same_raw_entry(first, second)
        and not (
            allow_direct_copy
            and isinstance(first, IndirectObject)
            and isinstance(second, DictionaryObject)
        )
    ):
        raise fail("shading function reference differs")
    original = first.get_object()
    updated = second.get_object()
    if not isinstance(original, DictionaryObject) or not isinstance(updated, DictionaryObject):
        raise fail("shading function dictionary differs")
    kind = resolved_get(original, "/FunctionType")
    if not isinstance(kind, int) or kind != resolved_get(updated, "/FunctionType"):
        raise fail("shading function type differs")
    return original, updated, kind


def _check_function_array(
    first: ArrayObject,
    second: PdfObject,
    target: tuple[Decimal, ...] | None,
    context: tuple[int, bool],
) -> None:
    if not isinstance(second, ArrayObject) or len(first) != len(second):
        raise fail("shading function array differs")
    for index, (old, new) in enumerate(zip(first, second, strict=True)):
        child_target = None if target is None else (target[index],)
        _check_function_structure(old, new, 1, child_target, (context[0] + 1, context[1]))


def _check_function_structure(
    first: PdfObject,
    second: PdfObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
    context: tuple[int, bool] = (0, False),
) -> None:
    depth, allow_direct_copy = context
    if depth > _MAX_FUNCTION_DEPTH:
        raise fail("shading function nesting is too deep")
    if isinstance(first, ArrayObject):
        _check_function_array(first, second, target, context)
        return
    original, updated, kind = _function_pair(first, second, allow_direct_copy=allow_direct_copy)
    if (
        isinstance(first, IndirectObject)
        and isinstance(second, DictionaryObject)
        and kind != _EXPONENTIAL_FUNCTION
    ):
        raise fail("only exponential functions may be copied into direct shadings")
    _check_function_shape(original, updated, kind)
    _check_function_range(original, updated, channels, target)
    if kind == 0:
        _check_sampled_function(original, updated, channels, target)
    elif kind == _EXPONENTIAL_FUNCTION:
        _check_exponential_function(original, updated, channels, target)
    elif kind == _STITCHING_FUNCTION:
        _check_stitching_children(original, updated, channels, target, depth)


def _compare_shading(
    before: _Shading,
    after: _Shading,
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    """Check unchanged geometry and the requested affine color map independently."""
    if before.ref != after.ref or before.kind != after.kind or before.protected != after.protected:
        raise fail("shading resource selection changed")
    first, second = before.value, after.value
    allowed = {"/Function", "/Decode", "/Background"}
    if isinstance(first, StreamObject):
        allowed.update({"/Length", "/Filter", "/DecodeParms"})
    if set(first) - allowed != set(second) - allowed or any(
        not _same_raw_entry(first.raw_get(key), second.raw_get(key))
        for key in first
        if key not in allowed
    ):
        raise fail("shading geometry or color space changed")
    if before.protected or not plan.selector.shadings or not plan.selector.selects(before.kind):
        return
    if isinstance(plan.operation, Background):
        return
    _check_transfer_function(
        selected=True, active=before.transfer_function or after.transfer_function, paint="shading"
    )
    channels = 1 if resolved_get(first, "/ColorSpace") == "/DeviceGray" else 3
    target = (
        ColorValue.from_rgb8(
            plan.operation.target, "DeviceGray" if channels == 1 else "DeviceRGB"
        ).components
        if isinstance(plan.operation, SetColor)
        else None
    )
    _check_shading_background(first, second, target)
    if resolved_get(first, "/ShadingType") in _MESH_TYPES:
        _check_mesh_decode(before, after, target, decoders)
    if "/Function" in first:
        _check_function_structure(
            first.raw_get("/Function"),
            second.raw_get("/Function"),
            channels,
            target,
            (0, before.ref.number == 0),
        )
    _check_shading_function(before, after, channels, target, decoders)


def _canvas_color(plan: TransformPlan, kind: Classification) -> tuple[int, int, int] | None:
    """Return the canvas color the operation requires on a page of this classification."""
    operation = plan.operation
    if isinstance(operation, Background):
        if kind == "ambiguous":
            raise fail("an accepted background plan has an ambiguous page")
        return operation.color if kind == "implicit" else None
    if isinstance(operation, Invert) and operation.canvas == "invert" and kind != "explicit":
        return (0, 0, 0)
    return None


def _check_canvas(
    decoder: IndependentContentDecoder,
    canvas: PageCanvas,
    geometry: PageGeometry | None,
    color: tuple[int, int, int],
    *,
    tagged: bool,
) -> None:
    if geometry is None:
        raise fail("a page without valid boxes has a canvas")
    check_canvas_group(geometry, color)
    content = ContentStream(None, decoder.reader)
    content.set_data(decoder.decode_stream(canvas.stream))
    check_canvas_program(content, geometry, color, tagged=tagged)


def _page_canvas(  # noqa: PLR0913 - one page's canvas and its expectations
    candidate: tuple[IndependentContentDecoder, SpaceBuilder],
    page_index: int,
    canvas: PageCanvas | None,
    geometry: PageGeometry | None,
    color: tuple[int, int, int] | None,
    *,
    tagged: bool,
) -> list[tuple[DeviceSpace, tuple[int, int, int]]]:
    """Check a page's canvas and return its color when a DefaultRGB space remaps it."""
    if (canvas is None) != (color is None):
        raise fail("canvas pages differ from the background classification")
    if canvas is None or color is None:
        return []
    decoder, builder = candidate
    _check_canvas(decoder, canvas, geometry, color, tagged=tagged)
    device = _canvas_space(decoder, builder, page_index)
    return [] if device.default is None else [(device, color)]


def _canvas_space(
    decoder: IndependentContentDecoder, builder: SpaceBuilder, page_index: int
) -> DeviceSpace:
    """Return DeviceRGB with the DefaultRGB space of a candidate page, if any."""
    resources = _dictionary(resolved_get(decoder.reader.pages[page_index], "/Resources"))
    try:
        return builder.device(resources, "DeviceRGB")
    except SpaceError as error:
        raise fail(str(error)) from error


def _canvas_components(color: tuple[int, int, int]) -> tuple[Decimal, ...]:
    return ColorValue.from_rgb8(color, "DeviceRGB").components


def _compare_protected(
    original: _PageModel,
    candidate: _PageModel,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    if (
        original.images != candidate.images
        or original.protected_images != candidate.protected_images
    ):
        raise fail("image uses or protected roles changed")
    if original.protected != candidate.protected:
        raise fail("soft-mask content references differ")
    for ref in sorted(original.protected, key=lambda item: (item.number, item.generation)):
        if decoders[0].decode_stream(ref) != decoders[1].decode_stream(ref):
            raise fail("soft-mask content changed")


@final
@dataclass(frozen=True, slots=True)
class _PageUses:
    """Keep only references needed after a page's paints have been checked."""

    streams: set[ObjectRef]
    images: set[ObjectRef]
    protected_images: set[ObjectRef]
    protected: set[ObjectRef]
    blend_states: set[ObjectRef]
    protected_blend_states: set[ObjectRef]
    direct_blends: set[tuple[ObjectRef, str]]

    @classmethod
    def from_model(cls, model: _PageModel) -> _PageUses:
        """Capture one page's resource uses without retaining its paint operations."""
        return cls(
            model.streams,
            model.images,
            model.protected_images,
            model.protected,
            model.blend_states,
            model.protected_blend_states,
            model.direct_blends,
        )


def _selected_shading(before: _Shading, plan: TransformPlan, selected_page: bool) -> bool:
    return (
        selected_page
        and not before.protected
        and not isinstance(plan.operation, Background)
        and plan.selector.shadings
        and plan.selector.selects(before.kind)
    )


def _record_selected_shading(
    before: _Shading,
    after: _Shading,
    selected_refs: set[ObjectRef],
    selected_direct: set[tuple[ObjectRef, str]],
) -> None:
    selected_refs.update(_shading_refs(before))
    if after.direct_binding is not None:
        selected_direct.add(after.direct_binding)
        selected_refs.add(after.direct_binding[0])


def _check_page_shadings(
    models: tuple[_PageModel, _PageModel],
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    refs: tuple[set[ObjectRef], set[ObjectRef], set[tuple[ObjectRef, str]]],
    *,
    selected_page: bool = True,
) -> bool:
    original, updated = models
    selected_refs, changed_refs, selected_direct = refs
    if len(original.shadings) != len(updated.shadings):
        raise fail("shading uses differ")
    for before, after in zip(original.shadings, updated.shadings, strict=True):
        if selected_page:
            _compare_shading(before, after, plan, decoders)
        elif changed_refs & _shading_refs(before):
            raise fail("unselected page shading was revised")
        selected = _selected_shading(before, plan, selected_page)
        if (
            not selected
            and before.ref.number == 0
            and not _same_raw_entry(before.value, after.value)
        ):
            raise fail("unselected direct shading changed")
        if selected:
            _record_selected_shading(before, after, selected_refs, selected_direct)
        elif changed_refs & _shading_refs(before):
            raise fail("unselected shading was revised")
    return any(changed_refs & _shading_refs(shading) for shading in original.shadings)


def _calculator_suffixes(operation: ColorOperation, outputs: int) -> set[bytes]:
    if isinstance(operation, Invert):
        return {(b" 1 exch sub " + str(outputs).encode() + b" -1 roll") * outputs}
    if not isinstance(operation, SetColor):
        raise fail("calculator rewrite has no affine operation")
    rgb = ColorValue.from_rgb8(operation.target, "DeviceRGB").components
    gray = ColorValue.from_rgb8(operation.target, "DeviceGray").components
    targets = (rgb, gray) if outputs == 1 else (rgb,)
    suffixes = {
        b" pop" * outputs + b" " + b" ".join(format_number(item) for item in target)
        for target in targets
        if len(target) == outputs
    }
    if outputs == 1:
        suffixes.update(b" pop " + format_number(item) for item in rgb)
    return suffixes


def _check_calculator_revisions(
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    """Require calculator rewrites to append only the affine output transform."""

    def read(stream: StreamObject) -> bytes:
        indirect = stream.indirect_reference
        if indirect is None:
            raise fail("calculator function is not indirect")
        return decoders[0].decode_stream(ObjectRef(indirect.idnum, indirect.generation))

    for revision in plan.object_revisions:
        ref = revision.ref
        value = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
        if (
            not isinstance(value, StreamObject)
            or resolved_get(value, "/FunctionType") != _CALCULATOR_FUNCTION
        ):
            continue
        function = parse_function(value, read)
        original = decoders[0].decode_stream(ref).rstrip()
        updated = decoders[1].decode_stream(ref)
        if not original.endswith(b"}"):
            raise fail("calculator program has no closing brace")
        suffixes = _calculator_suffixes(plan.operation, function.outputs)
        if updated not in {original[:-1] + suffix + b" }" for suffix in suffixes}:
            raise fail("calculator program differs from affine rewrite")


def _apply_transparency(state: _State, graphics: DictionaryObject) -> None:
    """Track blend mode, constant fill alpha, and the soft mask that a fill composites with."""
    if "/BM" in graphics:
        state.blended = _blends(resolved_get(graphics, "/BM"))
    if "/ca" in graphics:
        alpha = graphics["/ca"]
        # An unreadable alpha counts as transparent.
        state.fill_alpha = float(alpha) if isinstance(alpha, (NumberObject, FloatObject)) else 0.0
    if "/SMask" in graphics:
        mask_name = graphics["/SMask"]
        state.soft_mask = not (isinstance(mask_name, NameObject) and mask_name == "/None")


def _blends(value: object) -> bool:
    """Report whether a /BM value may select a non-normal blend mode."""
    names = value if isinstance(value, ArrayObject) else [value]
    return not names or not all(
        isinstance(name, NameObject) and name in _NORMAL_BLENDS for name in names
    )


def _blend_names(value: object) -> tuple[str, ...]:
    if isinstance(value, NameObject):
        return (str(value),)
    if isinstance(value, ArrayObject) and all(isinstance(item, NameObject) for item in value):
        return tuple(str(item) for item in value)
    raise fail("blend mode is not a name or name array")


def _check_blend_revisions(
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    originals: list[_PageUses],
) -> set[ObjectRef]:
    """Check that inverted content blends with the dual modes and other uses keep theirs."""
    states = set().union(*(originals[index].blend_states for index in plan.selected_pages))
    protected = set().union(*(model.protected_blend_states for model in originals))
    operation = plan.operation
    swaps = (
        isinstance(operation, Invert)
        and operation.canvas == "invert"
        and plan.selector == PaintSelector()
    )
    revised = {revision.ref for revision in plan.object_revisions} & (states | protected)
    for ref in sorted(states | protected, key=lambda item: (item.number, item.generation)):
        before = _dictionary(IndirectObject(ref.number, ref.generation, decoders[0].reader))
        after = _dictionary(IndirectObject(ref.number, ref.generation, decoders[1].reader))
        if before is None or after is None:
            raise fail("blend graphics state is not a dictionary")
        if set(before) != set(after) or any(
            not _same_raw_entry(before.raw_get(key), after.raw_get(key))
            for key in before
            if key != "/BM"
        ):
            raise fail("blend graphics state changed outside its blend mode")
        modes = _blend_names(resolved_get(before, "/BM"))
        expected = (
            tuple(INVERSION_DUALS.get(mode, "") for mode in modes)
            if swaps and ref in states and ref not in protected
            else modes
        )
        if _blend_names(resolved_get(after, "/BM")) != expected:
            raise fail("blend mode differs from the operation contract")
    return revised


def _check_state_blends(before: PdfObject, after: PdfObject, *, swaps: bool) -> None:
    """Check one ExtGState entry: the same reference, or a dictionary with the dual modes."""
    if isinstance(before, IndirectObject) or isinstance(after, IndirectObject):
        if not _same_raw_entry(before, after):
            raise fail("blend resources changed outside their blend modes")
        return
    if not isinstance(before, DictionaryObject) or not isinstance(after, DictionaryObject):
        raise fail("blend resources changed outside their blend modes")
    if set(before) != set(after) or any(
        not _same_raw_entry(before.raw_get(key), after.raw_get(key))
        for key in before
        if key != "/BM"
    ):
        raise fail("blend graphics state changed outside its blend mode")
    if "/BM" not in before:
        return
    modes = _blend_names(resolved_get(before, "/BM"))
    expected = tuple(INVERSION_DUALS.get(mode, "") for mode in modes) if swaps else modes
    if _blend_names(resolved_get(after, "/BM")) != expected:
        raise fail("blend mode differs from the operation contract")


def _check_resource_blends(
    before: DictionaryObject,
    after: DictionaryObject,
    *,
    swaps: bool,
    shading_changed: bool = False,
    selected_names: set[str] | None = None,
) -> None:
    """Check that revised resources differ only in the blend modes of direct ExtGStates."""
    if set(before) != set(after) or any(
        not _same_raw_entry(before.raw_get(key), after.raw_get(key))
        for key in before
        if key != "/ExtGState" and (key != "/Shading" or not shading_changed)
    ):
        raise fail("blend resources changed outside their blend modes")
    states, updated = before.raw_get("/ExtGState"), after.raw_get("/ExtGState")
    if (
        not isinstance(states, DictionaryObject)
        or not isinstance(updated, DictionaryObject)
        or set(states) != set(updated)
    ):
        raise fail("blend resources changed outside their blend modes")
    for key in states:
        _check_state_blends(
            states.raw_get(key),
            updated.raw_get(key),
            swaps=swaps and (selected_names is None or str(key) in selected_names),
        )


def _check_revised_shading_names(
    before: DictionaryObject,
    after: DictionaryObject,
    ref: ObjectRef,
    selected: set[tuple[ObjectRef, str]],
) -> None:
    """Allow only selected direct shading names to change in a stream's resources."""
    first = _dictionary(resolved_get(before, "/Shading"))
    second = _dictionary(resolved_get(after, "/Shading"))
    if first is None or second is None or set(first) != set(second):
        raise fail("appearance shading names differ")
    for name in first:
        if (ref, str(name)) not in selected and not _same_raw_entry(
            first.raw_get(name), second.raw_get(name)
        ):
            raise fail("unselected appearance shading changed")


def _resource_category_changed(
    before: DictionaryObject, after: DictionaryObject, name: str
) -> bool:
    """Compare one resource category, including its presence."""
    if (name in before) != (name in after):
        return True
    return name in before and not _same_raw_entry(before.raw_get(name), after.raw_get(name))


def _check_revised_stream_resource_values(
    first: DictionaryObject,
    second: DictionaryObject,
    ref: ObjectRef,
    selected: tuple[set[tuple[ObjectRef, str]], set[tuple[ObjectRef, str]]],
    *,
    swaps: bool,
) -> None:
    """Check a stream's combined shading and blend resource changes."""
    selected_direct, direct_blends = selected
    shading_changed = _resource_category_changed(first, second, "/Shading")
    if shading_changed:
        _check_revised_shading_names(first, second, ref, selected_direct)
    blend_changed = _resource_category_changed(first, second, "/ExtGState")
    names = {name for owner, name in direct_blends if owner == ref}
    if not blend_changed and shading_changed and not names:
        if set(first) != set(second) or any(
            not _same_raw_entry(first.raw_get(key), second.raw_get(key))
            for key in first
            if key != "/Shading"
        ):
            raise fail("appearance shading resources changed outside shadings")
        return
    if not swaps or not names:
        raise fail("blend resource revision is outside inverted content")
    _check_resource_blends(
        first,
        second,
        swaps=swaps,
        shading_changed=shading_changed,
        selected_names=names,
    )


def _check_unrevised_direct_blends(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    direct_blends: set[tuple[ObjectRef, str]],
    revised: set[ObjectRef],
    *,
    swaps: bool,
) -> None:
    """Require selected direct blend modes to satisfy the contract without a resource revision."""
    for ref in {owner for owner, _ in direct_blends} - revised:
        before = _dictionary(IndirectObject(ref.number, ref.generation, decoders[0].reader))
        after = _dictionary(IndirectObject(ref.number, ref.generation, decoders[1].reader))
        first = _dictionary(resolved_get(before, "/Resources")) if before is not None else None
        second = _dictionary(resolved_get(after, "/Resources")) if after is not None else None
        if first is None or second is None:
            raise fail("direct blend resources are not dictionaries")
        names = {name for owner, name in direct_blends if owner == ref}
        _check_resource_blends(first, second, swaps=swaps, selected_names=names)


def _check_stream_blend_revisions(
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    originals: list[_PageUses],
    selected_direct: set[tuple[ObjectRef, str]],
) -> set[ObjectRef]:
    """Check Form and appearance resource revisions that swap direct ExtGState blend modes."""
    streams = set().union(*(originals[index].streams for index in plan.selected_pages))
    direct_blends = set().union(*(originals[index].direct_blends for index in plan.selected_pages))
    protected = set().union(*(model.protected for model in originals))
    operation = plan.operation
    swaps = (
        isinstance(operation, Invert)
        and operation.canvas == "invert"
        and plan.selector == PaintSelector()
    )
    revised: set[ObjectRef] = set()
    for revision in plan.object_revisions:
        if {name for name, _ in revision.entries} != {"/Resources"}:
            continue
        ref = revision.ref
        if ref not in streams or ref in protected:
            raise fail("resource revision is outside inverted content")
        before = _dictionary(IndirectObject(ref.number, ref.generation, decoders[0].reader))
        after = _dictionary(IndirectObject(ref.number, ref.generation, decoders[1].reader))
        first = _dictionary(resolved_get(before, "/Resources")) if before is not None else None
        second = _dictionary(resolved_get(after, "/Resources")) if after is not None else None
        if first is None or second is None:
            raise fail("revised resources are not dictionaries")
        _check_revised_stream_resource_values(
            first, second, ref, (selected_direct, direct_blends), swaps=swaps
        )
        revised.add(ref)
    _check_unrevised_direct_blends(decoders, direct_blends, revised, swaps=swaps)
    return revised


def _check_contract(
    source: bytes,
    candidate: bytes,
    plan: TransformPlan,
    policy: InspectionPolicy,
    *,
    inventories: tuple[DocumentInventory | None, DocumentInventory | None] = (None, None),
) -> DocumentInventory:
    source_inventory, candidate_inventory = inventories
    if source_inventory is None:
        source_inventory = inspect_bytes(source, policy)
    candidate_policy = replace(policy, max_input_bytes=policy.max_output_bytes)
    # An unchanged plan verifies the source against itself; its frozen inventory is reused.
    if candidate_inventory is None:
        candidate_inventory = (
            source_inventory if candidate == source else inspect_bytes(candidate, candidate_policy)
        )
    decoders = (
        IndependentContentDecoder(source, source_inventory, policy=policy),
        IndependentContentDecoder(candidate, candidate_inventory, policy=candidate_policy),
    )
    _check_paint_contract(plan, policy, (source_inventory, candidate_inventory), decoders)
    return candidate_inventory


def _check_paint_contract(
    plan: TransformPlan,
    policy: InspectionPolicy,
    inventories: tuple[DocumentInventory, DocumentInventory],
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    builders = (
        SpaceBuilder(decoders[0], plan.cmyk_profile, plan.cmyk_conversion),
        SpaceBuilder(decoders[1], plan.cmyk_profile, plan.cmyk_conversion),
    )
    parsed = (_ParsedStreams(decoders[0]), _ParsedStreams(decoders[1]))
    changed = {revision.stream for revision in plan.revisions}
    changed_objects = {revision.ref for revision in plan.object_revisions}
    image_revisions = {
        revision.ref
        for revision in plan.object_revisions
        if is_image_revision(decoders[0], revision.ref)
    }
    annotation_revisions, annotation_pages = check_annotation_revisions(
        decoders, inventories[0], plan
    )
    rebound = {update.page for update in plan.isolation.updates}
    canvases = {canvas.page: canvas for canvas in plan.canvases}
    tagged = inventories[0].catalog_features.structure_tree
    affected = []
    selected_shading_refs: set[ObjectRef] = set()
    selected_direct: set[tuple[ObjectRef, str]] = set()
    originals: list[_PageUses] = []
    screens = _Screens.create(policy)
    for page_index in range(inventories[0].page_count):
        page = inventories[0].page_refs[page_index]
        geometry = inventories[0].page_geometry[page_index]
        canvas = canvases.get(page)
        original = _PageModel(decoders[0], builders[0], parsed[0], exact=True)
        original.run_page(inventories[0], page_index)
        kind, background = classify(original.marks, geometry)
        remapped = _page_canvas(
            (decoders[1], builders[1]),
            page_index,
            canvas,
            geometry,
            _canvas_color(plan, kind) if page_index in plan.selected_pages else None,
            tagged=tagged,
        )
        updated = _PageModel(decoders[1], builders[1], parsed[1], exact=False)
        updated.run_page(inventories[1], page_index, skip_canvas=canvas is not None)
        _check_transfer_function(
            selected=(
                page_index in plan.selected_pages
                and plan.images == "recolor"
                and not isinstance(plan.operation, Background)
            ),
            active=original.image_transfer_function or updated.image_transfer_function,
            paint="image",
        )
        _compare_protected(original, updated, decoders)
        screens.load_page(
            builders,
            (original, updated),
            (remapped[0][0], _canvas_components(remapped[0][1])) if remapped else None,
        )
        for device, color in remapped:
            shown = screens.screen(PaintColor("DeviceRGB", _canvas_components(color), device), 1)
            if not _same_color(
                shown, PaintColor("DeviceRGB", _canvas_components(color)), float(SCREEN_TOLERANCE)
            ):
                raise fail("a default color space remaps the canvas color")
        _compare_page(
            (original, updated),
            plan,
            background,
            screens,
            selected=page_index in plan.selected_pages,
        )
        originals.append(_PageUses.from_model(original))
        streams = original.streams | original.protected
        shading_changed = _check_page_shadings(
            (original, updated),
            plan,
            decoders,
            (selected_shading_refs, changed_objects, selected_direct),
            selected_page=page_index in plan.selected_pages,
        )
        if (
            page in rebound
            or canvas is not None
            or changed & streams
            or changed_objects & streams
            or shading_changed
            or image_revisions & original.images
            or page_index in annotation_pages
        ):
            affected.append(page_index)
    planned_direct = {
        (copy.new, name) for copy in plan.isolation.copies for name, _ in copy.shadings
    }
    if not planned_direct <= selected_direct:
        raise fail("resource copy changes an unselected direct shading")
    check_inline_images(
        decoders,
        inventories[0],
        plan,
        set().union(*(originals[index].streams for index in plan.selected_pages)),
        inline_clear_codes(policy.max_lzw_clear_codes),
    )
    check_image_revisions(
        decoders,
        inventories[0],
        plan,
        image_revisions,
        (
            set().union(*(originals[index].images for index in plan.selected_pages)),
            set().union(*(model.protected_images for model in originals)),
        ),
    )
    blend_revisions = _check_blend_revisions(plan, decoders, originals)
    blend_revisions |= _check_stream_blend_revisions(plan, decoders, originals, selected_direct)
    if not changed_objects <= (
        selected_shading_refs | image_revisions | annotation_revisions | blend_revisions
    ):
        raise fail("object revision is outside selected color surfaces")
    _check_calculator_revisions(plan, decoders)
    if plan.affected_pages != tuple(affected):
        raise fail("affected page metadata differs from revised streams")


def verify_transform(
    source: bytes,
    candidate: bytes,
    plan: TransformPlan,
    *,
    policy: InspectionPolicy | None = None,
) -> VerificationReport:
    """Check a candidate against the plan's byte edits and the operation's color contract."""
    report, _ = _verify_transform_with_inventory(
        source, candidate, plan, policy or InspectionPolicy()
    )
    return report


def _check_plan(source: bytes, plan: TransformPlan) -> str:
    if plan.rejected:
        raise VerificationError("a rejected plan cannot be verified", check="plan")
    digest = hashlib.sha256(source).hexdigest()
    if plan.input_sha256 != digest:
        raise VerificationError("plan input hash differs from source", check="plan")
    if (
        tuple(sorted((*plan.selected_pages, *plan.skipped_pages))) != plan.requested_pages
        or (plan.skipped_pages and not plan.allow_partial)
        or {item.page_index for item in plan.skipped_blockers} != set(plan.skipped_pages)
    ):
        raise VerificationError("plan page selection metadata is inconsistent", check="plan")
    return digest


def _verify_transform_with_inventory(
    source: bytes,
    candidate: bytes,
    plan: TransformPlan,
    policy: InspectionPolicy,
    *,
    source_inventory: DocumentInventory | None = None,
) -> tuple[VerificationReport, DocumentInventory]:
    """Verify using the optional inventory of these exact source bytes and policy."""
    if len(candidate) > policy.max_output_bytes:
        raise VerificationError(
            "candidate exceeds output byte limit",
            check="document",
            code=RejectionCode.RESOURCE_LIMIT,
        )
    digest = _check_plan(source, plan)
    candidate_inventory: DocumentInventory | None = None

    def inspect_candidate() -> DocumentInventory:
        nonlocal candidate_inventory
        candidate_policy = replace(policy, max_input_bytes=policy.max_output_bytes)
        candidate_inventory = inspect_bytes(candidate, candidate_policy)
        return candidate_inventory

    if plan.unchanged:
        if candidate != source:
            raise VerificationError("an unchanged plan requires identical bytes", check="plan")
        report = VerificationReport(digest, digest, (), original_prefix=True)
    else:
        report = _verify_content_batch_candidate(
            source,
            candidate,
            plan.revisions,
            policy=policy,
            isolation=plan.isolation,
            canvases=plan.canvases,
            object_revisions=plan.object_revisions,
            inspect_candidate=inspect_candidate,
        )
    try:
        with parser_errors_as(fail):
            inventory = _check_contract(
                source,
                candidate,
                plan,
                policy,
                inventories=(source_inventory, candidate_inventory),
            )
    except InspectionError as error:
        raise VerificationError(str(error), check="paint_contract", code=error.code) from error
    return report, inventory
