import hashlib
import itertools
import re
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from io import BytesIO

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
    read_object,
)

from nvert.services.pdf_v2.annotations import parse_default_appearance
from nvert.services.pdf_v2.appearances import appearance_ref_roles, qualified_appearance
from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, channel, format_number, quantize
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError, VerificationError, parser_errors_as
from nvert.services.pdf_v2.functions import FunctionError, parse_function
from nvert.services.pdf_v2.inline_images import (
    InlineImage,
    inline_clear_codes,
    recolor_inline_samples,
    scan_inline_images,
)
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.lzw import INLINE_MAX_CLEAR_CODES, inline_lzw_length
from nvert.services.pdf_v2.operations import (
    Background,
    ColorOperation,
    Invert,
    PaintOperation,
    SetColor,
)
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.profiles import SCREEN_TOLERANCE, ScreenTable
from nvert.services.pdf_v2.resolve import SpaceBuilder, has_no_own_color, load_colors, screen_color
from nvert.services.pdf_v2.spaces import (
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
from nvert.services.pdf_v2.types import (
    AnnotationInventory,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    PageCanvas,
    PageGeometry,
    VerificationReport,
)
from nvert.services.pdf_v2.verify import verify_content_batch_candidate
from nvert.services.pdf_v2.verify_background import (
    IDENTITY,
    Classification,
    FirstMark,
    Mark,
    Marks,
    Matrix,
    PathShape,
    check_canvas_program,
    classify,
    compose,
    finite,
    numbers,
    unit_square,
)

# pypdf parses reals as floats; comparison allows the plan's six-place target encoding.
_TOLERANCE = 1e-6
_SHADING_PATTERN = 2
_STITCHING_FUNCTION = 3
_CALCULATOR_FUNCTION = 4
_EXPONENTIAL_FUNCTION = 2
_MAX_FUNCTION_DEPTH = 8
_IMAGE_BITS = 8
_MIN_INLINE_FILTER_CHAIN_LENGTH = 1
_MAX_INLINE_FILTER_CHAIN_LENGTH = 8
_MAX_INLINE_SAMPLES = 4 * 1024 * 1024
_TIFF_PREDICTOR = 2
_PNG_PREDICTORS = range(10, 16)
_PUSHBUTTON_FLAG = 1 << 16
_RADIO_FLAG = 1 << 15
_RICH_TEXT_FLAG = 1 << 25
_MAX_FIELD_DEPTH = 32
_INDEXED_SPACE_LENGTH = 4
_IMAGE_CHAIN_LENGTH = 2
_IMAGE_BASE_FILTERS = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_IMAGE_PLAIN_FILTERS = frozenset(
    {"/RunLengthDecode", "/RL", "/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"}
)
_MESH_TYPES = frozenset({4, 5, 6, 7})
_MESH_COORDINATE_VALUES = 4
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_WHITESPACE = b"\x00\t\n\f\r "
_DELIMITERS = _WHITESPACE + b"()<>[]{}/%"
_COMPONENTS = {"DeviceGray": 1, "DeviceRGB": 3, "DeviceCMYK": 4}
_DEVICE_OPERATORS: dict[bytes, DeviceFamily] = {
    b"g": "DeviceGray",
    b"rg": "DeviceRGB",
    b"k": "DeviceCMYK",
}
_COLOR_OPERATORS = frozenset(
    {b"g", b"G", b"rg", b"RG", b"k", b"K", b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN"}
)
# Path-painting operators: paint kind, uses fill, uses stroke.
_PATH_PAINTS = {
    **dict.fromkeys((b"S", b"s"), ("path_stroke", False, True)),
    **dict.fromkeys((b"f", b"F", b"f*"), ("path_fill", True, False)),
    **dict.fromkeys((b"B", b"B*", b"b", b"b*"), ("path_fill_stroke", True, True)),
}
_TEXT_SHOWS = frozenset({b"Tj", b"TJ", b"'", b'"'})
_PATH_CONSTRUCTION = frozenset({b"m", b"l", b"c", b"v", b"y", b"h", b"re"})
_CLIPPING_TEXT_MODE = 4
_FILL_MODES = frozenset({0, 2, 4, 6})
_STROKE_MODES = frozenset({1, 2, 5, 6})
# Nested Form, soft-mask, and glyph executions; deeper content is not verified.
_MAX_DEPTH = 12
_MAX_CODE = 255
_RGB_CHANNELS = 3
_GRAY_CHANNELS = 1
_ANNOTATION_ENTRIES = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/FreeText": (("/DA", "text"),),
    "/Widget": (("/MK", "path_fill"), ("/DA", "text")),
}

type _Operation = tuple[list[PdfObject], bytes]
type _RawColorOp = tuple[bytes, tuple[Decimal | None, ...]]


@dataclass(frozen=True, slots=True)
class _Color:
    family: str
    components: tuple[Decimal, ...]
    # The resolved color space; None only for the showing text's color inside a glyph.
    space: Space | SpaceError | None = None
    # The tiling pattern that scn or SCN selected in a Pattern space.
    pattern: ObjectRef | None = None


_BLACK = _Color("DeviceGray", (Decimal(0),), DeviceSpace("DeviceGray"))
# The color of the text that shows a Type 3 glyph, inside the glyph description.
_INHERITED = _Color("Inherited", ())


@dataclass(frozen=True, slots=True)
class _Paint:
    kind: str
    fill: _Color | None
    stroke: _Color | None


@dataclass(frozen=True, slots=True)
class _Shading:
    ref: ObjectRef
    kind: str
    value: DictionaryObject


@dataclass(slots=True)
class _State:
    fill: _Color = _BLACK
    stroke: _Color = _BLACK
    render_mode: int = 0
    # The selected font when it is a Type 3 font.
    font: DictionaryObject | None = None
    # Geometry facts for background classification.
    ctm: Matrix = IDENTITY
    known: bool = True
    clips: tuple[tuple[Matrix, tuple[float, float, float, float]], ...] = ()
    clipped: bool = False
    fill_alpha: float = 1.0
    soft_mask: bool = False
    optional: bool = False
    grouped: bool = False

    def copy(self) -> _State:
        return replace(self)


@dataclass(slots=True)
class _GlyphUse:
    """Record which text colors a glyph description paints with."""

    fill: bool = False
    stroke: bool = False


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
    # Open marked-content sequences; True for optional content.
    marked: list[bool] = field(default_factory=list)

    def optional(self, state: _State) -> bool:
        """Report whether content at this point is optional content."""
        return state.optional or any(self.marked)


def _fail(message: str) -> VerificationError:
    return VerificationError(message, check="paint_contract")


def _numbers(
    operands: Sequence[PdfObject], count: int, raw: tuple[Decimal | None, ...] | None
) -> tuple[Decimal, ...]:
    if len(operands) != count or not all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in operands
    ):
        raise _fail("color operator has invalid operands")
    if raw is not None:
        if len(raw) != count or any(item is None for item in raw):
            raise _fail("raw color operands differ from parsed operations")
        return tuple(item for item in raw if item is not None)
    return tuple(Decimal(str(item)) for item in operands)


def _dictionary(value: object) -> DictionaryObject | None:
    resolved = value.get_object() if isinstance(value, PdfObject) else None
    return resolved if isinstance(resolved, DictionaryObject) else None


def _own_resources(owner: DictionaryObject, inherited: DictionaryObject) -> DictionaryObject:
    resources = _dictionary(owner.get("/Resources"))
    return inherited if resources is None else resources


def _resource(resources: DictionaryObject, category: str, name: PdfObject) -> PdfObject | None:
    entries = _dictionary(resources.get(category))
    value = entries.get(name) if entries is not None else None
    return value.get_object() if isinstance(value, PdfObject) else None


def _resolved(resolve: Callable[[], Space]) -> Space | SpaceError:
    try:
        return resolve()
    except SpaceError as error:
        return error


def _initial(space: Space | SpaceError) -> _Color:
    if isinstance(space, SpaceError):
        return _Color("Unresolved", (), space)
    return _Color(family_name(space), initial_components(space), space)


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
        color = _Color(family, _numbers(operands, _COMPONENTS[family], raw), space)
    elif lower == b"cs":
        if len(operands) != 1 or not isinstance(operands[0], NameObject):
            raise _fail("color space operator has invalid operands")
        name = operands[0].encode("utf-8", "surrogateescape")
        color = _initial(_resolved(lambda: spaces.named(resources, name)))
    elif isinstance(current.space, PatternSpace):
        color = _pattern_color(current, resources, operands, raw)
    else:
        if current.space is None:
            raise _fail("glyph color uses the text color space")
        count = len(operands) if isinstance(current.space, SpaceError) else channels(current.space)
        color = _Color(current.family, _numbers(operands, count, raw), current.space)
    if stroke:
        state.stroke = color
    else:
        state.fill = color


def _pattern_color(
    current: _Color,
    resources: DictionaryObject,
    operands: list[PdfObject],
    raw: tuple[Decimal | None, ...] | None,
) -> _Color:
    """Return the color that scn selects: base components, then a tiling pattern name."""
    if not operands or not isinstance(operands[-1], NameObject):
        raise _fail("pattern color has no pattern name")
    entry = _indirect_entry(_dictionary(resources.get("/Pattern")), operands[-1])
    space = current.space
    count = channels(space) if isinstance(space, PatternSpace) else 0
    components = _numbers(operands[:-1], count, None if raw is None else raw[:-1])
    return _Color("Pattern", components, space, _ref(entry))


def _exact_operands(
    raw_colors: list[_RawColorOp] | None, index: int, operator: bytes
) -> tuple[Decimal | None, ...] | None:
    if raw_colors is None:
        return None
    if index >= len(raw_colors) or raw_colors[index][0] != operator:
        raise _fail("raw color operators differ from parsed operations")
    return raw_colors[index][1]


def _type3_font(value: PdfObject | None) -> DictionaryObject | None:
    font = _dictionary(value)
    return font if font is not None and font.get("/Subtype") == "/Type3" else None


def _string_bytes(value: PdfObject) -> bytes:
    if isinstance(value, TextStringObject):
        return value.original_bytes
    if isinstance(value, ByteStringObject):
        return bytes(value)
    raise _fail("text operand is not a string")


def _shown_codes(operands: list[PdfObject], operator: bytes) -> bytes:
    if operator == b"TJ":
        if len(operands) != 1 or not isinstance(operands[0], ArrayObject):
            raise _fail("text array operand is invalid")
        return b"".join(
            _string_bytes(item)
            for item in operands[0]
            if isinstance(item, (TextStringObject, ByteStringObject))
        )
    if not operands:
        raise _fail("text operand is missing")
    return _string_bytes(operands[-1])


def _difference_names(font: DictionaryObject) -> dict[int, str]:
    encoding = _dictionary(font.get("/Encoding"))
    differences = encoding.get("/Differences") if encoding is not None else None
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
        raise _fail("invoked content is not an indirect stream")
    return entry


def _ref(entry: IndirectObject) -> ObjectRef:
    return ObjectRef(entry.idnum, entry.generation)


def _present(dictionary: DictionaryObject, key: str) -> bool:
    value = dictionary.get(key)
    return value is not None and not isinstance(value.get_object(), NullObject)


def _opaque_image(xobject: StreamObject, state: _State) -> bool:
    alpha = xobject.get("/SMaskInData")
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
    matrix_value = xobject.get("/Matrix")
    matrix = IDENTITY if matrix_value is None else _six(matrix_value)
    box = _four(xobject.get("/BBox"))
    ctm = compose(matrix, state.ctm) if matrix is not None else None
    if state.known and ctm is not None and box is not None and finite(ctm):
        bbox = (min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3]))
        result.ctm, result.clips = ctm, (*state.clips, (ctm, bbox))
    else:
        result.known = False
    result.optional = scope.optional(state) or _present(xobject, "/OC")
    result.grouped = state.grouped or _dictionary(xobject.get("/Group")) is not None
    return result


def _six(value: PdfObject) -> Matrix | None:
    resolved = value.get_object()
    items = numbers(list(resolved), 6) if isinstance(resolved, ArrayObject) else None
    return None if items is None else (items[0], items[1], items[2], items[3], items[4], items[5])


def _four(value: PdfObject | None) -> tuple[float, float, float, float] | None:
    resolved = value.get_object() if value is not None else None
    items = numbers(list(resolved), 4) if isinstance(resolved, ArrayObject) else None
    return None if items is None else (items[0], items[1], items[2], items[3])


def _stencil(xobject: StreamObject) -> bool:
    mask = xobject.get("/ImageMask")
    # pypdf's BooleanObject is truthy even when false; compare its value.
    return isinstance(mask, BooleanObject) and mask.value is True


def _geometry(scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes) -> bool:
    """Track geometry state; return True for an operator that only affects it."""
    if operator == b"cm":
        values = numbers(operands, 6)
        ctm = None if values is None else compose(_matrix(values), state.ctm)
        if ctm is not None and finite(ctm):
            state.ctm = ctm
        else:
            state.known = False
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
    else:
        return False
    return True


class _PageModel:
    """Model one page and every Form, soft mask, and glyph it executes, without native records."""

    def __init__(
        self, decoder: IndependentContentDecoder, spaces: SpaceBuilder, *, exact: bool
    ) -> None:
        self._decoder = decoder
        self._spaces = spaces
        self._exact = exact
        self.instructions: list[_Operation] = []
        self.paints: list[_Paint] = []
        self.shadings: list[_Shading] = []
        self.images: set[ObjectRef] = set()
        self.protected_images: set[ObjectRef] = set()
        self.shading_patterns: set[ObjectRef] = set()
        self.streams: set[ObjectRef] = set()
        self.protected: set[ObjectRef] = set()
        self._active: list[ObjectRef] = []
        self._glyphs: dict[tuple[ObjectRef, int, int, bool], _GlyphUse] = {}
        self._masks: set[tuple[ObjectRef, int]] = set()
        self._fonts: list[DictionaryObject] = []
        self._next_invocation = 0
        self.marks = Marks()
        self._black = _BLACK
        self._patterns: set[tuple[ObjectRef, int]] = set()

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
        resources = _dictionary(reader.pages[page_index].get("/Resources")) or DictionaryObject()
        self.streams.update(inventory.page_contents[page_index].streams)
        operations, decoded = _page_operations(
            reader, self._decoder, page_index, skip_first=skip_canvas
        )
        black = _initial(_resolved(lambda: self._spaces.device(resources, "DeviceGray")))
        self._black = black
        self._run(operations, decoded, _Scope(resources), _State(black, black))

    def _enter(self, ref: ObjectRef, scope: _Scope, state: _State) -> None:
        if ref in self._active or len(self._active) >= _MAX_DEPTH:
            raise _fail("content invocation is recursive or too deep")
        (self.protected if scope.protected else self.streams).add(ref)
        decoded = self._decoder.decode_stream(ref)
        content = ContentStream(None, self._decoder.reader)
        content.set_data(decoded)
        self._next_invocation += 1
        scope.invocation = self._next_invocation
        self._active.append(ref)
        self._run(content.operations, decoded, scope, state)
        self._active.pop()

    def _run(
        self, operations: list[_Operation], decoded: bytes, scope: _Scope, state: _State
    ) -> None:
        raw_colors = _raw_color_ops(decoded) if self._exact and not scope.protected else None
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
            raise _fail("raw color operators differ from parsed operations")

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
            raise _fail("uncolored glyph sets a color")
        operands, operator = operation
        _set_color(state, scope.resources, operands, operator, raw=raw, spaces=self._spaces)

    def _execute(
        self, scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
    ) -> None:
        if _geometry(scope, state, operands, operator) or self._paint(scope, state, operator):
            return
        if operator == b"Tr" and len(operands) == 1 and isinstance(operands[0], NumberObject):
            state.render_mode = int(operands[0])
        elif operator == b"Tf" and operands:
            state.font = _type3_font(_resource(scope.resources, "/Font", operands[0]))
        elif operator == b"gs" and len(operands) == 1:
            self._graphics_state(scope, state, operands[0])
        elif operator == b"d1" and scope.glyph:
            scope.uncolored = True
        elif operator == b"Do":
            self._xobject(scope, state, operands)
        elif operator == b"INLINE IMAGE":
            self._inline_image(scope, state)
        else:
            self._show_or_shade(scope, state, operands, operator)

    def _inline_image(self, scope: _Scope, state: _State) -> None:
        if scope.uncolored:
            raise _fail("image inside an uncolored glyph")
        if not scope.protected:
            square = unit_square(state.ctm) if state.known else None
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
        entry = _indirect_entry(_dictionary(scope.resources.get("/Shading")), name)
        shading = _dictionary(entry)
        if shading is None:
            raise _fail("shading resource is invalid")
        self.shadings.append(_Shading(_ref(entry), "shading", shading))
        self._mark(scope, state, None, "shading", None)

    def _paint(self, scope: _Scope, state: _State, operator: bytes) -> bool:
        """End a path with a painting or no-op operator; return False for other operators."""
        if operator in _PATH_PAINTS:
            kind, fill, stroke = _PATH_PAINTS[operator]
            bounds, single = scope.path.close(known=state.known)
            paint = (state.fill if fill else None, state.stroke if stroke else None)
            self._add(scope, state, kind, *paint, bounds=bounds, single=single)
        elif operator == b"n":
            scope.path.close(known=state.known)
        else:
            return False
        self._apply_clip(scope, state)
        return True

    @staticmethod
    def _apply_clip(scope: _Scope, state: _State) -> None:
        state.clipped = state.clipped or scope.pending_clip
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
            transparent=state.fill_alpha < 1 or state.soft_mask,
            optional=scope.optional(state),
            grouped=state.grouped,
        )

    def _add(  # noqa: PLR0913 - a paint, its colors, and its geometry
        self,
        scope: _Scope,
        state: _State,
        kind: str,
        fill: _Color | None,
        stroke: _Color | None,
        *,
        bounds: tuple[float, float, float, float] | None = None,
        single: bool = False,
    ) -> None:
        """Record a paint, then run the tiling patterns its colors use."""
        self._record(scope, state, kind, (fill, stroke), bounds=bounds, single=single)
        for color in (fill, stroke):
            if color is not None and color.family == "Pattern":
                self._pattern(scope, state, color, kind)

    def _pattern(self, scope: _Scope, state: _State, color: _Color, kind: str) -> None:
        """Run a pattern cell once per invocation, like the native interpreter."""
        if color.pattern is None:
            raise _fail("a paint uses no pattern")
        if scope.glyph:
            raise _fail("pattern inside a Type 3 glyph")
        reader = self._decoder.reader
        reference = IndirectObject(color.pattern.number, color.pattern.generation, reader)
        cell = _dictionary(reference) or DictionaryObject()
        if cell.get("/PatternType") == _SHADING_PATTERN:
            shading_ref = cell.raw_get("/Shading")
            if not isinstance(shading_ref, IndirectObject):
                raise _fail("pattern shading is not indirect")
            shading = _dictionary(shading_ref)
            if shading is None:
                raise _fail("pattern shading is invalid")
            self.shadings.append(_Shading(_ref(shading_ref), kind, shading))
            self.shading_patterns.add(color.pattern)
            return
        key = (color.pattern, scope.invocation)
        if key in self._patterns or color.pattern in self._active:
            return
        self._patterns.add(key)
        colored = color.space == PatternSpace()
        cell_scope = _Scope(
            _own_resources(cell, scope.resources), protected=scope.protected or not colored
        )
        initial = _State(self._black, self._black, known=False, optional=scope.optional(state))
        self._enter(color.pattern, cell_scope, initial)

    def _record(  # noqa: PLR0913 - a paint, its colors, and its geometry
        self,
        scope: _Scope,
        state: _State,
        kind: str,
        colors: tuple[_Color | None, _Color | None],
        *,
        bounds: tuple[float, float, float, float] | None,
        single: bool,
    ) -> None:
        """Record a paint; a glyph's channels that use the text colors belong to the text."""
        fill, stroke = colors
        if fill == _INHERITED:
            scope.uses.fill = True
            fill = None
        if stroke == _INHERITED:
            scope.uses.stroke = True
            stroke = None
        if scope.protected or (fill is None and stroke is None):
            return
        self.paints.append(_Paint("text" if scope.glyph else kind, fill, stroke))
        # A pattern fill covers like a fill but is never a provable solid background.
        pattern = fill is not None and fill.family == "Pattern"
        self._mark(scope, state, len(self.paints) - 1, kind, bounds, single=single, pattern=pattern)

    def _graphics_state(self, scope: _Scope, state: _State, name: PdfObject) -> None:
        graphics = _dictionary(_resource(scope.resources, "/ExtGState", name))
        if graphics is None:
            raise _fail("missing graphics state")
        if "/ca" in graphics:
            alpha = graphics["/ca"]
            # An unreadable alpha counts as transparent.
            state.fill_alpha = (
                float(alpha) if isinstance(alpha, (NumberObject, FloatObject)) else 0.0
            )
        if "/SMask" in graphics:
            mask_name = graphics["/SMask"]
            state.soft_mask = not (isinstance(mask_name, NameObject) and mask_name == "/None")
        font = graphics.get("/Font")
        if isinstance(font, ArrayObject) and font:
            state.font = _type3_font(font[0])
        mask = _dictionary(graphics.get("/SMask"))
        if mask is None:
            return
        if scope.glyph:
            raise _fail("soft mask inside a Type 3 glyph")
        entry = _indirect_entry(mask, "/G")
        ref = _ref(entry)
        key = (ref, scope.invocation)
        if key in self._masks or ref in self._active:
            return
        self._masks.add(key)
        group = _dictionary(entry) or DictionaryObject()
        resources = _own_resources(group, scope.resources)
        self._enter(ref, _Scope(resources, protected=True), _State())

    def _xobject(self, scope: _Scope, state: _State, operands: list[PdfObject]) -> None:
        if len(operands) != 1 or not isinstance(operands[0], NameObject):
            raise _fail("XObject operand is invalid")
        entry = _indirect_entry(_dictionary(scope.resources.get("/XObject")), operands[0])
        xobject = entry.get_object()
        if not isinstance(xobject, StreamObject):
            raise _fail("XObject is not a stream")
        if xobject.get("/Subtype") == "/Image":
            (self.protected_images if scope.protected else self.images).add(_ref(entry))
            square = unit_square(state.ctm) if state.known else None
            if _stencil(xobject):
                self._add(scope, state, "stencil_mask", state.fill, None, bounds=square)
            elif scope.uncolored:
                raise _fail("image in an uncolored glyph")
            elif not scope.protected:
                opaque = _opaque_image(xobject, state)
                self._mark(scope, state, None, "image", square, opaque=opaque)
            return
        if xobject.get("/Subtype") != "/Form" or scope.glyph:
            raise _fail("unsupported XObject invocation")
        resources = _own_resources(xobject, scope.resources)
        form_scope = _Scope(resources, protected=scope.protected)
        self._enter(_ref(entry), form_scope, _form_state(xobject, scope, state))

    def _show(
        self, scope: _Scope, state: _State, operands: list[PdfObject], operator: bytes
    ) -> None:
        if scope.glyph:
            raise _fail("text inside a Type 3 glyph")
        if state.render_mode >= _CLIPPING_TEXT_MODE:
            scope.text_clip = True
        if state.font is None:
            mode = state.render_mode
            fill = state.fill if mode in _FILL_MODES else None
            stroke = state.stroke if mode in _STROKE_MODES else None
            self._add(scope, state, "text", fill, stroke)
            return
        if state.render_mode != 0:
            raise _fail("Type 3 text uses an unqualified rendering mode")
        uses = _GlyphUse()
        for code in dict.fromkeys(_shown_codes(operands, operator)):
            glyph = self._glyph(scope, state.font, code)
            uses.fill = uses.fill or glyph.fill
            uses.stroke = uses.stroke or glyph.stroke
        self._add(
            scope,
            state,
            "text",
            state.fill if uses.fill else None,
            state.stroke if uses.stroke else None,
        )

    def _glyph(self, scope: _Scope, font: DictionaryObject, code: int) -> _GlyphUse:
        name = _difference_names(font).get(code)
        if name is None:
            raise _fail("Type 3 code has no glyph name")
        entry = _indirect_entry(_dictionary(font.get("/CharProcs")), name)
        key = (_ref(entry), scope.invocation, self._font_identity(font), scope.protected)
        if key not in self._glyphs:
            resources = _own_resources(font, scope.resources)
            glyph = _Scope(resources, glyph=True, protected=scope.protected)
            # The text matrix is not modeled, so glyph geometry is unknown.
            self._enter(key[0], glyph, _State(_INHERITED, _INHERITED, known=False))
            self._glyphs[key] = glyph.uses
        return self._glyphs[key]


def _quantize(value: Decimal) -> int:
    numerator, denominator = min(max(value, Decimal(0)), Decimal(1)).as_integer_ratio()
    return (510 * numerator + denominator) // (2 * denominator)


def _srgb8(color: _Color) -> tuple[int, ...]:
    channels = tuple(_quantize(item) for item in color.components)
    return channels * 3 if color.family == "DeviceGray" else channels


def _target(color: _Color, target: tuple[int, int, int]) -> _Color:
    red, green, blue = target
    if color.family == "DeviceGray" and red == green == blue:
        return _Color("DeviceGray", (Decimal(red) / 255,))
    return _Color("DeviceRGB", tuple(Decimal(item) / 255 for item in (red, green, blue)))


def _expected(color: _Color, operation: PaintOperation) -> _Color:
    """Return the color the operation requires for a selected paint."""
    if isinstance(operation, Invert):
        return _Color(
            color.family,
            tuple(Decimal(1) - min(max(item, Decimal(0)), Decimal(1)) for item in color.components),
        )
    if isinstance(operation, SetColor):
        return _target(color, operation.target)
    actual = _srgb8(color)
    if any(abs(a - b) > operation.tolerance for a, b in zip(actual, operation.source, strict=True)):
        return color
    return _target(color, operation.target)


def _same_color(actual: _Color | None, expected: _Color | None, tolerance: float) -> bool:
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


def _converted(color: _Color | None) -> bool:
    return (
        color is not None
        and color.space is not None
        and not isinstance(color.space, SpaceError)
        and bool(cie_specs(color.space))
    )


class _Screens:
    """Map colors of the original and candidate to equivalent screen colors."""

    def __init__(self, tables: tuple[ScreenTable, ScreenTable]) -> None:
        self._tables = tables

    @classmethod
    def load(
        cls,
        spaces: tuple[SpaceBuilder, SpaceBuilder],
        models: tuple[list[_PageModel], list[_PageModel]],
        policy: InspectionPolicy,
        canvases: Sequence[tuple[DeviceSpace, tuple[Decimal, ...]]] = (),
    ) -> _Screens:
        """Convert paint colors of each side, and candidate canvas colors, in its own data."""
        tables = []
        for side_index, (builder, side) in enumerate(zip(spaces, models, strict=True)):
            colors: list[tuple[Space, tuple[Decimal, ...]]] = [*(canvases if side_index else ())]
            colors += [
                (color.space, color.components)
                for model in side
                for paint in model.paints
                for color in (paint.fill, paint.stroke)
                if color is not None
                and color.space is not None
                and not isinstance(color.space, SpaceError)
            ]
            table = ScreenTable(policy)
            load_colors(table, builder, colors)
            tables.append(table)
        return cls((tables[0], tables[1]))

    def screen(self, color: _Color, side: int) -> _Color:
        """Return the equivalent screen color of a resolved color."""
        if color.space is None or isinstance(color.space, SpaceError):
            raise _fail("a selected color has no resolved color space")
        try:
            value = screen_color(self._tables[side], color.space, color.components)
        except SpaceError as error:
            raise _fail(str(error)) from error
        if value is None:
            raise _fail("a selected color has no screen color")
        return _Color(value.family, value.components)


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


def _skip_comment(stream: BytesIO) -> None:
    while stream.read(1) not in (b"", b"\r", b"\n"):
        pass


def _read_word(stream: BytesIO, first: bytes) -> bytes:
    word = bytearray(first)
    while character := stream.read(1):
        if character[0] in _DELIMITERS:
            stream.seek(-1, 1)
            break
        word.extend(character)
    return bytes(word)


def _next_inline_character(stream: BytesIO) -> bytes:
    while character := stream.read(1):
        if character == b"%":
            _skip_comment(stream)
        elif character[0] not in _WHITESPACE:
            return character
    return b""


def _inline_image_settings(stream: BytesIO) -> dict[str, PdfObject]:
    settings: dict[str, PdfObject] = {}
    while character := _next_inline_character(stream):
        if character == b"I":
            if stream.read(1) != b"D" or stream.read(1) not in _WHITESPACE:
                raise _fail("inline image has no ID separator")
            break
        stream.seek(-1, 1)
        key = read_object(stream, None)
        if not _next_inline_character(stream):
            raise _fail("inline image parameter has no value")
        stream.seek(-1, 1)
        value = read_object(stream, None)
        if not isinstance(key, NameObject) or str(key) in settings:
            raise _fail("inline image parameters are invalid")
        settings[str(key)] = value
    else:
        raise _fail("inline image has no ID")
    return settings


def _inline_filters(raw_filter: PdfObject | None) -> tuple[str, ...]:
    plain = {"/AHx", "/ASCIIHexDecode", "/A85", "/ASCII85Decode", "/RL", "/RunLengthDecode"}
    compressed = {"/Fl", "/FlateDecode", "/LZW", "/LZWDecode"}
    if raw_filter is None:
        return ()
    if isinstance(raw_filter, NameObject):
        name = str(raw_filter)
        if name not in plain | compressed:
            raise _fail("inline image filter is unsupported")
        return (name,)
    if isinstance(raw_filter, ArrayObject):
        if not _MIN_INLINE_FILTER_CHAIN_LENGTH <= len(
            raw_filter
        ) <= _MAX_INLINE_FILTER_CHAIN_LENGTH or not all(
            isinstance(item, NameObject) for item in raw_filter
        ):
            raise _fail("inline image filter chain is unsupported")
        names = tuple(str(item) for item in raw_filter)
        if any(name not in plain for name in names[:-1]) or names[-1] not in (plain | compressed):
            raise _fail("inline image filter chain is unsupported")
        return names
    raise _fail("inline image filter is unsupported")


def _inline_image_length(settings: dict[str, PdfObject]) -> tuple[int, tuple[str, ...]]:
    width = settings.get("/W", settings.get("/Width"))
    height = settings.get("/H", settings.get("/Height"))
    bits = settings.get("/BPC", settings.get("/BitsPerComponent"))
    space = settings.get("/CS", settings.get("/ColorSpace"))
    if (
        not isinstance(width, NumberObject)
        or not isinstance(height, NumberObject)
        or not isinstance(bits, NumberObject)
        or width <= 0
        or height <= 0
        or bits not in (1, 2, 4, _IMAGE_BITS)
        or not isinstance(space, NameObject)
        or set(settings)
        - {
            "/W",
            "/Width",
            "/H",
            "/Height",
            "/BPC",
            "/BitsPerComponent",
            "/CS",
            "/ColorSpace",
            "/F",
            "/Filter",
        }
        or ("/F" in settings and "/Filter" in settings)
    ):
        raise _fail("inline image parameters are unsupported")
    channels = {"/G": 1, "/DeviceGray": 1, "/RGB": 3, "/DeviceRGB": 3}.get(str(space))
    if channels is None:
        raise _fail("inline image color space is unsupported")
    if bits != _IMAGE_BITS and channels != 1:
        raise _fail("inline image packed color space is unsupported")
    length = ((width * channels * bits + 7) // 8) * height
    if length > _MAX_INLINE_SAMPLES:
        raise _fail("inline image sample count exceeds the qualified limit")
    return length, _inline_filters(settings.get("/F", settings.get("/Filter")))


def _filtered_inline_length(stream: BytesIO, filter_name: str) -> int:
    start = stream.tell()
    if filter_name in ("/Fl", "/FlateDecode"):
        length = _flate_inline_length(stream.read())
        stream.seek(start + length)
        return length
    if filter_name in ("/LZW", "/LZWDecode"):
        try:
            length = inline_lzw_length(stream.read(), max_clear_codes=INLINE_MAX_CLEAR_CODES)
        except InspectionError as error:
            raise _fail("inline image LZW data is invalid") from error
        stream.seek(start + length)
        return length
    if filter_name in ("/AHx", "/ASCIIHexDecode"):
        marker = b">"
    elif filter_name in ("/A85", "/ASCII85Decode"):
        marker = b"~>"
    else:
        return _run_length_inline_length(stream)
    end = stream.getvalue().find(marker, start)
    if end < 0:
        raise _fail("inline image has no filter end marker")
    stream.seek(end + len(marker))
    return stream.tell() - start


def _flate_inline_length(data: bytes) -> int:
    try:
        decoder = zlib.decompressobj()
        samples = decoder.decompress(data, _MAX_INLINE_SAMPLES + 1)
    except zlib.error as error:
        raise _fail("inline image Flate data is invalid") from error
    if len(samples) > _MAX_INLINE_SAMPLES or not decoder.eof:
        raise _fail("inline image Flate stream is incomplete or too large")
    return len(data) - len(decoder.unused_data)


def _run_length_inline_length(stream: BytesIO) -> int:
    start = stream.tell()
    while token := stream.read(1):
        if token[0] == 128:  # noqa: PLR2004 - RunLength end marker
            return stream.tell() - start
        count = token[0] + 1 if token[0] < 128 else 1  # noqa: PLR2004
        if len(stream.read(count)) != count:
            break
    raise _fail("inline image has no filter end marker")


def _skip_inline_image(stream: BytesIO) -> None:
    """Skip an inline image independently of native lexical spans."""
    length, filters = _inline_image_length(_inline_image_settings(stream))
    if filters:
        start = stream.tell()
        length = _filtered_inline_length(stream, filters[0])
        stream.seek(start)
    if len(stream.read(length)) != length or stream.read(1) not in _WHITESPACE:
        raise _fail("inline image data length differs")
    if _next_inline_character(stream) != b"E" or stream.read(1) != b"I":
        raise _fail("inline image has no EI")
    trailing = stream.read(1)
    if trailing and trailing[0] not in _DELIMITERS:
        raise _fail("inline image EI is not delimited")
    if trailing:
        stream.seek(-1, 1)


def _raw_color_ops(decoded: bytes) -> list[_RawColorOp]:
    """Read exact numeric operands while pypdf independently parses the instructions."""
    stream = BytesIO(decoded)
    operands: list[Decimal | None] = []
    colors: list[_RawColorOp] = []
    while token := stream.read(1):
        if token[0] in _WHITESPACE:
            continue
        if token == b"%":
            _skip_comment(stream)
            continue
        if token.isalpha() or token in (b"'", b'"'):
            operator = _read_word(stream, token)
            if operator == b"BI":
                _skip_inline_image(stream)
                operands.clear()
                continue
            if operator in _COLOR_OPERATORS:
                colors.append((operator, tuple(operands)))
            operands.clear()
            continue
        stream.seek(-1, 1)
        start = stream.tell()
        read_object(stream, None)
        raw = decoded[start : stream.tell()]
        operands.append(Decimal(raw.decode("ascii")) if _NUMBER.fullmatch(raw) else None)
    return colors


def _compare_page(
    models: tuple[_PageModel, _PageModel],
    plan: TransformPlan,
    background: int | None,
    screens: _Screens,
) -> None:
    """Compare paints; the background operation changes only the proven background paint."""
    original, candidate = models
    if candidate.instructions != original.instructions:
        raise _fail("non-color instructions differ")
    operation = plan.operation
    # Equal non-color instructions over unchanged resources yield the same paint uses.
    for index, (before, after) in enumerate(zip(original.paints, candidate.paints, strict=True)):
        # Unselected paints keep their exact color, so they need no screen conversion.
        kept = (
            index != background
            if isinstance(operation, Background)
            else not plan.selector.selects(before.kind)
        )
        for raw_source, raw_actual in ((before.fill, after.fill), (before.stroke, after.stroke)):
            if raw_source is not None and raw_source.pattern in original.shading_patterns:
                if raw_source != raw_actual:
                    raise _fail("shading pattern selection changed")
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
                    _target(source, operation.color)
                    if isinstance(operation, Background)
                    else _expected(source, operation)
                )
                actual = screens.screen(raw_actual, 1) if raw_actual is not None else None
                converted = _converted(raw_source) or _converted(raw_actual)
                tolerance = float(SCREEN_TOLERANCE) if converted else _TOLERANCE
            if not _same_color(actual, expected, tolerance):
                raise _fail("paint color differs from the requested operation")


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
            and value.get("/FunctionType") == _STITCHING_FUNCTION
        ):
            pending.append(value.get("/Functions"))
    return refs


def _function_values(
    shading: _Shading, decoder: IndependentContentDecoder, inputs: tuple[float, ...]
) -> tuple[float, ...]:
    """Evaluate a shading's functions with this reader's decoded stream bytes."""
    entry = shading.value.get("/Function")
    if entry is None:
        raise _fail("shading has no function")

    def read(stream: StreamObject) -> bytes:
        ref = stream.indirect_reference
        if ref is None:
            raise _fail("function stream is not indirect")
        return decoder.decode_stream(ObjectRef(ref.idnum, ref.generation))

    try:
        functions = entry if isinstance(entry, ArrayObject) else [entry]
        return tuple(value for item in functions for value in parse_function(item, read)(inputs))
    except FunctionError as error:
        raise _fail(str(error)) from error


def _check_shading_background(
    first: DictionaryObject,
    second: DictionaryObject,
    target: tuple[Decimal, ...] | None,
) -> None:
    original = first.get("/Background")
    if original is None:
        return
    updated = second.get("/Background")
    if not isinstance(original, ArrayObject) or not isinstance(updated, ArrayObject):
        raise _fail("shading background differs")
    for index, (old, new) in enumerate(zip(original, updated, strict=True)):
        expected = 1 - float(old) if target is None else float(target[index])
        if abs(float(new) - expected) > _TOLERANCE:
            raise _fail("shading background differs")


def _check_mesh_decode(
    before: _Shading,
    after: _Shading,
    target: tuple[Decimal, ...] | None,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    if decoders[0].decode_stream(before.ref) != decoders[1].decode_stream(after.ref):
        raise _fail("mesh packed data changed")
    original = before.value.get("/Decode")
    updated = after.value.get("/Decode")
    if not isinstance(original, ArrayObject) or not isinstance(updated, ArrayObject):
        raise _fail("mesh Decode differs")
    for index, (old, new) in enumerate(zip(original, updated, strict=True)):
        expected = float(old)
        if before.value.get("/Function") is None and index >= _MESH_COORDINATE_VALUES:
            channel = (index - _MESH_COORDINATE_VALUES) // 2
            expected = 1 - expected if target is None else float(target[channel])
        if abs(float(new) - expected) > _TOLERANCE:
            raise _fail("mesh color Decode differs")


def _check_shading_function(
    before: _Shading,
    after: _Shading,
    channels: int,
    target: tuple[Decimal, ...] | None,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    original = before.value.get("/Function")
    if original is None:
        return
    function = original[0] if isinstance(original, ArrayObject) else original

    def read(stream: StreamObject) -> bytes:
        ref = stream.indirect_reference
        if ref is None:
            raise _fail("function stream is not indirect")
        return decoders[0].decode_stream(ObjectRef(ref.idnum, ref.generation))

    parsed = parse_function(function, read)
    values = [(low, (low + high) / 2, high) for low, high in parsed.domain]
    for inputs in itertools.product(*values):
        old = _function_values(before, decoders[0], inputs)
        new = _function_values(after, decoders[1], inputs)
        if len(old) != channels or len(new) != channels:
            raise _fail("shading function output count differs")
        for index, (source, actual) in enumerate(zip(old, new, strict=True)):
            expected = 1 - min(max(source, 0), 1) if target is None else float(target[index])
            if abs(actual - expected) > _TOLERANCE:
                raise _fail("shading function color differs")


def _same_function_entry(first: PdfObject, second: PdfObject) -> bool:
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
            and all(_same_function_entry(old, new) for old, new in zip(first, second, strict=True))
        )
    if isinstance(first, DictionaryObject) or isinstance(second, DictionaryObject):
        return (
            isinstance(first, DictionaryObject)
            and isinstance(second, DictionaryObject)
            and set(first) == set(second)
            and all(_same_function_entry(first.raw_get(key), second.raw_get(key)) for key in first)
        )
    return first == second


def _function_array(value: PdfObject | None, count: int) -> tuple[float, ...]:
    if not isinstance(value, ArrayObject) or len(value) != count:
        raise _fail("shading function numeric array differs")
    try:
        return tuple(float(item) for item in value)
    except (TypeError, ValueError, OverflowError) as error:
        raise _fail("shading function numeric array is invalid") from error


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
            raise _fail("shading function entries are not an affine rewrite")


def _check_function_range(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
) -> None:
    original = first.get("/Range")
    if original is None:
        if second.get("/Range") is not None:
            raise _fail("shading function gained a range")
        return
    old = _function_array(original, 2 * channels)
    new = _function_array(second.get("/Range"), 2 * channels)
    _check_mapped_values(old, new, target, range_values=True)


def _check_function_shape(first: DictionaryObject, second: DictionaryObject, kind: int) -> None:
    allowed = {
        0: {"/Decode", "/Range"},
        _EXPONENTIAL_FUNCTION: {"/C0", "/C1", "/Range"},
        _STITCHING_FUNCTION: {"/Range"},
        _CALCULATOR_FUNCTION: {"/Range"},
    }.get(kind)
    if allowed is None:
        raise _fail("unsupported shading function type")
    if isinstance(first, StreamObject):
        allowed.update({"/Length", "/Filter", "/DecodeParms"})
    if set(first) - allowed != set(second) - allowed or any(
        not _same_function_entry(first.raw_get(key), second.raw_get(key))
        for key in first
        if key not in allowed
    ):
        raise _fail("shading function structure differs")


def _check_sampled_function(
    first: DictionaryObject,
    second: DictionaryObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
) -> None:
    original_decode = first.get("/Decode", first.get("/Range"))
    old = _function_array(original_decode, 2 * channels)
    new = _function_array(second.get("/Decode"), 2 * channels)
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
    children = first.get("/Functions")
    updated = second.get("/Functions")
    if not isinstance(children, ArrayObject) or not isinstance(updated, ArrayObject):
        raise _fail("stitching function children differ")
    for old, new in zip(children, updated, strict=True):
        _check_function_structure(old, new, channels, target, depth + 1)


def _function_pair(
    first: PdfObject, second: PdfObject
) -> tuple[DictionaryObject, DictionaryObject, int]:
    if (
        isinstance(first, IndirectObject) or isinstance(second, IndirectObject)
    ) and not _same_function_entry(first, second):
        raise _fail("shading function reference differs")
    original = first.get_object()
    updated = second.get_object()
    if not isinstance(original, DictionaryObject) or not isinstance(updated, DictionaryObject):
        raise _fail("shading function dictionary differs")
    kind = original.get("/FunctionType")
    if not isinstance(kind, int) or kind != updated.get("/FunctionType"):
        raise _fail("shading function type differs")
    return original, updated, kind


def _check_function_array(
    first: ArrayObject,
    second: PdfObject,
    target: tuple[Decimal, ...] | None,
    depth: int,
) -> None:
    if not isinstance(second, ArrayObject) or len(first) != len(second):
        raise _fail("shading function array differs")
    for index, (old, new) in enumerate(zip(first, second, strict=True)):
        child_target = None if target is None else (target[index],)
        _check_function_structure(old, new, 1, child_target, depth + 1)


def _check_function_structure(
    first: PdfObject,
    second: PdfObject,
    channels: int,
    target: tuple[Decimal, ...] | None,
    depth: int = 0,
) -> None:
    if depth > _MAX_FUNCTION_DEPTH:
        raise _fail("shading function nesting is too deep")
    if isinstance(first, ArrayObject):
        _check_function_array(first, second, target, depth)
        return
    original, updated, kind = _function_pair(first, second)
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
    if before.ref != after.ref or before.kind != after.kind:
        raise _fail("shading resource selection changed")
    first, second = before.value, after.value
    allowed = {"/Function", "/Decode", "/Background"}
    if isinstance(first, StreamObject):
        allowed.update({"/Length", "/Filter", "/DecodeParms"})
    if set(first) - allowed != set(second) - allowed or any(
        first.raw_get(key) != second.raw_get(key) for key in first if key not in allowed
    ):
        raise _fail("shading geometry or color space changed")
    if not plan.selector.shadings or not plan.selector.selects(before.kind):
        return
    if isinstance(plan.operation, Background):
        return
    channels = 1 if first.get("/ColorSpace") == "/DeviceGray" else 3
    target = (
        ColorValue.from_rgb8(
            plan.operation.target, "DeviceGray" if channels == 1 else "DeviceRGB"
        ).components
        if isinstance(plan.operation, SetColor)
        else None
    )
    _check_shading_background(first, second, target)
    if first.get("/ShadingType") in _MESH_TYPES:
        _check_mesh_decode(before, after, target, decoders)
    if "/Function" in first:
        _check_function_structure(
            first.raw_get("/Function"), second.raw_get("/Function"), channels, target
        )
    _check_shading_function(before, after, channels, target, decoders)


def _canvas_color(plan: TransformPlan, kind: Classification) -> tuple[int, int, int] | None:
    """Return the canvas color the operation requires on a page of this classification."""
    operation = plan.operation
    if isinstance(operation, Background):
        if kind == "ambiguous":
            raise _fail("an accepted background plan has an ambiguous page")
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
        raise _fail("a page without valid boxes has a canvas")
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
        raise _fail("canvas pages differ from the background classification")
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
    resources = _dictionary(decoder.reader.pages[page_index].get("/Resources"))
    try:
        return builder.device(resources, "DeviceRGB")
    except SpaceError as error:
        raise _fail(str(error)) from error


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
        raise _fail("image uses or protected roles changed")
    if original.protected != candidate.protected:
        raise _fail("soft-mask content references differ")
    for ref in sorted(original.protected, key=lambda item: (item.number, item.generation)):
        if decoders[0].decode_stream(ref) != decoders[1].decode_stream(ref):
            raise _fail("soft-mask content changed")


def _check_page_shadings(
    models: tuple[_PageModel, _PageModel],
    plan: TransformPlan,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    refs: tuple[set[ObjectRef], set[ObjectRef]],
) -> bool:
    original, updated = models
    selected_refs, changed_refs = refs
    if len(original.shadings) != len(updated.shadings):
        raise _fail("shading uses differ")
    for before, after in zip(original.shadings, updated.shadings, strict=True):
        _compare_shading(before, after, plan, decoders)
        selected = (
            not isinstance(plan.operation, Background)
            and plan.selector.shadings
            and plan.selector.selects(before.kind)
        )
        if selected:
            selected_refs.update(_shading_refs(before))
        elif changed_refs & _shading_refs(before):
            raise _fail("unselected shading was revised")
    return any(changed_refs & _shading_refs(shading) for shading in original.shadings)


def _calculator_suffixes(operation: ColorOperation, outputs: int) -> set[bytes]:
    if isinstance(operation, Invert):
        return {(b" 1 exch sub " + str(outputs).encode() + b" -1 roll") * outputs}
    if not isinstance(operation, SetColor):
        raise _fail("calculator rewrite has no affine operation")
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
            raise _fail("calculator function is not indirect")
        return decoders[0].decode_stream(ObjectRef(indirect.idnum, indirect.generation))

    for revision in plan.object_revisions:
        ref = revision.ref
        value = IndirectObject(ref.number, ref.generation, decoders[0].reader).get_object()
        if (
            not isinstance(value, StreamObject)
            or value.get("/FunctionType") != _CALCULATOR_FUNCTION
        ):
            continue
        function = parse_function(value, read)
        original = decoders[0].decode_stream(ref).rstrip()
        updated = decoders[1].decode_stream(ref)
        if not original.endswith(b"}"):
            raise _fail("calculator program has no closing brace")
        suffixes = _calculator_suffixes(plan.operation, function.outputs)
        if updated not in {original[:-1] + suffix + b" }" for suffix in suffixes}:
            raise _fail("calculator program differs from affine rewrite")


def _is_image_revision(decoder: IndependentContentDecoder, ref: ObjectRef) -> bool:
    value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    return isinstance(value, StreamObject) and value.get("/Subtype") == "/Image"


def _image_integer_parameter_is(
    entry: DictionaryObject, name: str, default: int, expected: int
) -> bool:
    item = entry.get(name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _check_flate_image_parameters(
    entry: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = entry.get("/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise _fail("revised image predictor is unqualified")
    if predictor == 1:
        if any(
            str(key) not in ({"/Predictor", "/EarlyChange"} if lzw else {"/Predictor"})
            for key in entry
        ):
            raise _fail("revised image filter parameters are unqualified")
        return
    if predictor not in _PNG_PREDICTORS and not (
        bits == _IMAGE_BITS and predictor == _TIFF_PREDICTOR
    ):
        raise _fail("revised image predictor is unqualified")
    if (
        any(str(key) not in allowed for key in entry)
        or not _image_integer_parameter_is(entry, "/Columns", 1, width)
        or not _image_integer_parameter_is(entry, "/Colors", 1, channels)
        or not _image_integer_parameter_is(entry, "/BitsPerComponent", _IMAGE_BITS, bits)
    ):
        raise _fail("revised image predictor dimensions are unqualified")


def _check_image_filter_parameters(
    name: str, raw: object, width: int, channels: int, bits: int
) -> None:
    entry = raw.get_object() if isinstance(raw, IndirectObject) else raw
    if entry is None or isinstance(entry, NullObject):
        return
    if not isinstance(entry, DictionaryObject):
        raise _fail("revised image filter parameters are invalid")
    if name in _IMAGE_PLAIN_FILTERS and entry:
        raise _fail("revised plain image filter has parameters")
    if name in ("/LZWDecode", "/LZW"):
        if not _image_integer_parameter_is(entry, "/EarlyChange", 1, 1):
            raise _fail("revised LZW parameters are unqualified")
        _check_flate_image_parameters(entry, width, channels, bits, lzw=True)
        return
    if name in _IMAGE_BASE_FILTERS:
        _check_flate_image_parameters(entry, width, channels, bits)


def _qualified_image_filter(
    source: StreamObject, width: int, channels: int, bits: int = _IMAGE_BITS
) -> None:
    value = source.get("/Filter")
    if value is None:
        if "/DecodeParms" in source:
            raise _fail("unfiltered image has decoder parameters")
        return
    names = tuple(str(item) for item in value) if isinstance(value, ArrayObject) else (str(value),)
    single = len(names) == 1 and names[0] in _IMAGE_BASE_FILTERS | _IMAGE_PLAIN_FILTERS
    chained = (
        len(names) == _IMAGE_CHAIN_LENGTH
        and names[0] in _IMAGE_PLAIN_FILTERS
        and names[1] in _IMAGE_BASE_FILTERS
    )
    if not (single or chained):
        raise _fail("revised image has an unqualified filter chain")
    parameters = source.get("/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise _fail("revised image filter parameters differ from the chain")
    for name, entry in zip(names, values, strict=True):
        _check_image_filter_parameters(name, entry, width, channels, bits)


def _image_palette(
    source: StreamObject, decoder: IndependentContentDecoder | None
) -> tuple[ColorFamily, int, bytes] | None:
    space = source.get("/ColorSpace")
    if (
        not isinstance(space, ArrayObject)
        or len(space) != _INDEXED_SPACE_LENGTH
        or str(space[0]) != "/Indexed"
    ):
        return None
    base = str(space[1])
    hival = space[2]
    lookup = space[3]
    data: bytes | None
    if isinstance(lookup, IndirectObject):
        value = lookup.get_object()
        if decoder is None or not isinstance(value, StreamObject):
            raise _fail("revised indexed image has an unqualified indirect lookup")
        data = decoder.decode_stream(ObjectRef(lookup.idnum, lookup.generation))
    else:
        data = (
            bytes(lookup)
            if isinstance(lookup, ByteStringObject)
            else lookup.original_bytes
            if isinstance(lookup, TextStringObject)
            else None
        )
    if (
        base not in ("/DeviceGray", "/DeviceRGB")
        or not isinstance(hival, int)
        or isinstance(hival, bool)
        or not 0 <= hival <= 255  # noqa: PLR2004 - the largest 8-bit index
        or data is None
        or len(data) != (hival + 1) * (1 if base == "/DeviceGray" else 3)
    ):
        raise _fail("revised indexed image has an invalid palette")
    family: ColorFamily = "DeviceGray" if base == "/DeviceGray" else "DeviceRGB"
    return family, hival, data


def _image_format(
    source: StreamObject, decoder: IndependentContentDecoder | None = None
) -> tuple[ColorFamily, int, int, tuple[int, bytes] | None, tuple[int, int] | None]:
    space = source.get("/ColorSpace")
    palette = _image_palette(source, decoder) if isinstance(space, ArrayObject) else None
    family = str(space)
    bits = source.get("/BitsPerComponent")
    if (
        (palette is None and family not in ("/DeviceGray", "/DeviceRGB"))
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, 8)
    ):
        raise _fail("revised image has an unqualified sample format")
    if any(key in source for key in ("/Matte", "/SMaskInData")):
        raise _fail("revised image has an unqualified mask or Decode mapping")
    if any(key in source for key in ("/Alternates", "/OPI")):
        raise _fail("revised image has alternate or proxy versions")
    channels = 1 if palette is not None or family == "/DeviceGray" else 3
    width, height = source.get("/Width"), source.get("/Height")
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
    ):
        raise _fail("revised image has invalid dimensions")
    color_family: ColorFamily = (
        palette[0] if palette is not None else "DeviceGray" if channels == 1 else "DeviceRGB"
    )
    palette_data = (palette[1], palette[2]) if palette is not None else None
    if bits != _IMAGE_BITS:
        if family != "/DeviceGray" and palette is None:
            raise _fail("revised packed image color space is unqualified")
        _qualified_image_filter(source, width, 1, bits)
        return color_family, 1, ((width * bits + 7) // 8) * height, palette_data, (bits, width)
    _qualified_image_filter(source, width, channels)
    return color_family, channels, width * height * channels, palette_data, None


def _image_decode(
    source: StreamObject, *, indexed: bool, channels: int, max_index: int = _MAX_CODE
) -> tuple[bool, ...]:
    if "/Decode" not in source:
        return ()
    raw = source.raw_get("/Decode")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise _fail("revised image Decode mapping is unqualified")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in raw):
        raise _fail("revised image Decode mapping has invalid bounds")
    if indexed:
        if tuple(raw) != (0, max_index):
            raise _fail("revised indexed image Decode mapping is unqualified")
        return ()
    pairs = tuple((raw[index], raw[index + 1]) for index in range(0, len(raw), 2))
    if any(pair not in ((0, 1), (1, 0)) for pair in pairs):
        raise _fail("revised image Decode mapping is unqualified")
    return tuple(pair == (1, 0) for pair in pairs)


def _image_soft_mask(source: StreamObject) -> ObjectRef | None:
    if "/SMask" not in source:
        return None
    raw = source.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise _fail("revised image soft mask is not indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise _fail("revised image soft mask is not a stream")
    width = mask.get("/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise _fail("revised image soft mask width is invalid")
    height = mask.get("/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise _fail("revised image soft mask height is invalid")
    if (
        mask.get("/Subtype") != "/Image"
        or _stencil(mask)
        or mask.get("/ColorSpace") != "/DeviceGray"
        or mask.get("/BitsPerComponent") != _IMAGE_BITS
        or mask.get("/Width") != source.get("/Width")
        or height != source.get("/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData"))
    ):
        raise _fail("revised image soft mask format is unqualified")
    _image_decode(mask, indexed=False, channels=1)
    _qualified_image_filter(mask, width, 1)
    return ObjectRef(raw.idnum, raw.generation)


def _expected_indexed_bytes(
    before: bytes, family: ColorFamily, hival: int, lookup: bytes, operation: PaintOperation
) -> bytes:
    channels = 1 if family == "DeviceGray" else 3
    entries = tuple(
        lookup[offset : offset + channels] for offset in range(0, len(lookup), channels)
    )
    replacements: dict[int, int] = {}
    for index in set(before):
        if index > hival:
            raise _fail("indexed image sample exceeds the palette")
        target = _expected_image_bytes(entries[index], family, operation)
        try:
            replacements[index] = entries.index(target)
        except ValueError as error:
            raise _fail("indexed image palette lacks a target color") from error
    return bytes(replacements[index] for index in before)


def _expected_image_bytes(
    before: bytes,
    family: ColorFamily,
    operation: PaintOperation,
    reversals: tuple[bool, ...] = (),
) -> bytes:
    channels = 1 if family == "DeviceGray" else 3
    flags = reversals or (False,) * channels
    expected = bytearray()
    for offset in range(0, len(before), channels):
        value = ColorValue(
            family,
            tuple(
                channel(_MAX_CODE - item if flags[index] else item)
                for index, item in enumerate(before[offset : offset + channels])
            ),
        )
        target = operation.apply(value)
        if target.family != family:
            raise _fail("image color changed to another family")
        expected.extend(
            _MAX_CODE - quantize(item) if flags[index] else quantize(item)
            for index, item in enumerate(target.components)
        )
    return bytes(expected)


def _expected_packed_bytes(
    before: bytes,
    packed: tuple[int, int],
    operation: PaintOperation,
    reversals: tuple[bool, ...],
    palette: tuple[ColorFamily, int, bytes] | None = None,
) -> bytes:
    bits, width = packed
    max_code = (1 << bits) - 1
    step = _MAX_CODE // max_code
    row_bytes = (width * bits + 7) // 8
    replacements: dict[int, int] = {}
    expected = bytearray(before)
    for row in range(len(before) // row_bytes):
        for column in range(width):
            bit = column * bits
            offset = row * row_bytes + bit // 8
            shift = 8 - bits - bit % 8
            code = (before[offset] >> shift) & max_code
            if code not in replacements:
                if palette is None:
                    target = _expected_image_bytes(
                        bytes((code * step,)), "DeviceGray", operation, reversals
                    )[0]
                    if target % step:
                        raise _fail("revised packed image target is not representable")
                    replacements[code] = target // step
                else:
                    target = _expected_indexed_bytes(bytes((code,)), *palette, operation)[0]
                    if target > max_code:
                        raise _fail("revised packed image palette index exceeds bit depth")
                    replacements[code] = target
            expected[offset] = (expected[offset] & ~(max_code << shift)) | (
                replacements[code] << shift
            )
    return bytes(expected)


def _expected_recolored_image(
    before: bytes,
    image_format: tuple[ColorFamily, tuple[int, bytes] | None, tuple[int, int] | None],
    operation: PaintOperation,
    reversals: tuple[bool, ...],
) -> bytes:
    family, palette, packed = image_format
    if packed is not None:
        indexed = (family, *palette) if palette is not None else None
        return _expected_packed_bytes(before, packed, operation, reversals, indexed)
    if palette is not None:
        return _expected_indexed_bytes(before, family, *palette, operation)
    return _expected_image_bytes(before, family, operation, reversals)


def _check_image_mask_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    mask_ref: ObjectRef,
    pixels: int,
) -> None:
    candidate = IndirectObject(ref.number, ref.generation, decoders[1].reader).get_object()
    if not isinstance(candidate, StreamObject) or _image_soft_mask(candidate) != mask_ref:
        raise _fail("revised image soft mask reference differs")
    mask_before, mask_after = (decoder.decode_stream(mask_ref) for decoder in decoders)
    if len(mask_before) != pixels:
        raise _fail("revised image soft mask sample count differs")
    if mask_after != mask_before:
        raise _fail("revised image soft mask pixels differ")


def _image_color_key(
    source: StreamObject, channels: int, max_code: int = _MAX_CODE
) -> tuple[tuple[int, int], ...] | None:
    if "/Mask" not in source:
        return None
    if "/SMask" in source:
        raise _fail("revised image has conflicting masks")
    raw = source.raw_get("/Mask")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise _fail("revised image color key mask is unqualified")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= max_code
        for value in raw
    ):
        raise _fail("revised image color key mask has invalid bounds")
    ranges = tuple((int(raw[index]), int(raw[index + 1])) for index in range(0, len(raw), 2))
    if any(low > high for low, high in ranges):
        raise _fail("revised image color key mask has reversed bounds")
    return ranges


def _check_image_color_key(
    source: StreamObject, before: bytes, after: bytes, channels: int
) -> None:
    ranges = _image_color_key(source, channels)
    if ranges is None:
        return
    for offset in range(0, len(before), channels):
        masked_before = all(
            low <= before[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        masked_after = all(
            low <= after[offset + index] <= high for index, (low, high) in enumerate(ranges)
        )
        if masked_before != masked_after:
            raise _fail("revised image color key transparency differs")


def _check_packed_image_color_key(
    source: StreamObject, before: bytes, after: bytes, packed: tuple[int, int]
) -> None:
    bits, width = packed
    ranges = _image_color_key(source, 1, (1 << bits) - 1)
    if ranges is None:
        return
    low, high = ranges[0]
    row_bytes = (width * bits + 7) // 8
    mask = (1 << bits) - 1
    for row in range(len(before) // row_bytes):
        for column in range(width):
            bit = column * bits
            offset = row * row_bytes + bit // 8
            shift = 8 - bits - bit % 8
            original = (before[offset] >> shift) & mask
            revised = (after[offset] >> shift) & mask
            if (low <= original <= high) != (low <= revised <= high):
                raise _fail("revised image color key transparency differs")


@dataclass(frozen=True, slots=True)
class _ImageExpectation:
    source: StreamObject
    before: bytes
    expected: bytes
    channels: int
    packed: tuple[int, int] | None


def _image_expectation(
    decoder: IndependentContentDecoder, ref: ObjectRef, operation: PaintOperation
) -> _ImageExpectation:
    """Decode a qualified source image and apply the operation to its samples."""
    source = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    if not isinstance(source, StreamObject):
        raise _fail("image is not a stream")
    family, channels, expected_count, palette, packed = _image_format(source, decoder)
    max_index = (1 << packed[0]) - 1 if packed is not None else _MAX_CODE
    reversals = _image_decode(
        source, indexed=palette is not None, channels=channels, max_index=max_index
    )
    before = decoder.decode_stream(ref)
    if len(before) != expected_count:
        raise _fail("image sample count differs from its dimensions")
    expected = _expected_recolored_image(before, (family, palette, packed), operation, reversals)
    return _ImageExpectation(source, before, expected, channels, packed)


def _check_image_pixels(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    ref: ObjectRef,
    operation: PaintOperation,
) -> None:
    """Check an image's decoded samples against the requested color operation."""
    image = _image_expectation(decoders[0], ref, operation)
    mask_ref = _image_soft_mask(image.source)
    after = decoders[1].decode_stream(ref)
    if after != image.expected:
        raise _fail("revised image pixels differ from the requested operation")
    if image.packed is None:
        _check_image_color_key(image.source, image.before, after, image.channels)
        pixels = len(image.before) // image.channels
    else:
        _check_packed_image_color_key(image.source, image.before, after, image.packed)
        bits, width = image.packed
        pixels = width * (len(image.before) // ((width * bits + 7) // 8))
    if mask_ref is not None:
        _check_image_mask_pixels(decoders, ref, mask_ref, pixels)


def _check_image_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    originals: list[_PageModel],
    inventory: DocumentInventory,
    plan: TransformPlan,
    refs: set[ObjectRef],
) -> None:
    image_uses = set().union(*(model.images for model in originals))
    protected_images = set().union(*(model.protected_images for model in originals))
    if refs & protected_images or not refs <= image_uses:
        raise _fail("revised image has no unprotected page use")
    if refs and inventory.catalog_features.output_intents:
        raise _fail("revised image may be remapped by an output intent")
    operation = _image_operation(plan, refs)
    if operation is None:
        return
    for ref in refs:
        _check_image_pixels(decoders, ref, operation)
    for ref in image_uses - refs - protected_images:
        _check_unrevised_image(decoders[0], ref, operation)


def _image_operation(plan: TransformPlan, refs: set[ObjectRef]) -> PaintOperation | None:
    """Return the operation that page images follow, or None when they must stay unchanged."""
    if plan.images != "recolor":
        if refs:
            raise _fail("image data changed under skip policy")
        return None
    if isinstance(plan.operation, Background):
        if refs:
            raise _fail("background operation revised image pixels")
        return None
    return plan.operation


def _check_unrevised_image(
    decoder: IndependentContentDecoder, ref: ObjectRef, operation: PaintOperation
) -> None:
    """Require that the operation leaves an unrevised page image's samples unchanged."""
    value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
    if isinstance(value, StreamObject) and _stencil(value):
        return
    image = _image_expectation(decoder, ref, operation)
    if image.expected != image.before:
        raise _fail("page image was not recolored")


def _annotation_color(value: object) -> ColorValue:
    if not isinstance(value, ArrayObject) or len(value) not in (_GRAY_CHANNELS, _RGB_CHANNELS):
        raise _fail("annotation color is not a Gray or RGB array")
    components = []
    for item in value:
        if isinstance(item, IndirectObject) or not isinstance(item, (NumberObject, FloatObject)):
            raise _fail("annotation color contains a nonnumeric component")
        component = Decimal(str(item))
        if not component.is_finite() or not 0 <= component <= 1:
            raise _fail("annotation color component is outside [0, 1]")
        components.append(component)
    family: ColorFamily = "DeviceGray" if len(components) == _GRAY_CHANNELS else "DeviceRGB"
    return ColorValue(family, tuple(components))


def _selected_annotation_entries(
    annotation: AnnotationInventory, plan: TransformPlan, reader: PdfReader
) -> tuple[str, ...]:
    selected = [
        name
        for name, kind in _ANNOTATION_ENTRIES.get(annotation.subtype or "", ())
        if name in annotation.color_entries and plan.selector.selects(kind)
    ]
    if (
        annotation.subtype == "/Widget"
        and "/DA" not in annotation.color_entries
        and plan.selector.text
    ):
        node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
        if (
            isinstance(node, DictionaryObject)
            and _inherited_field_type(node) != "/Btn"
            and _inherited_default_appearance(reader, node) is not None
        ):
            selected.append("/DA")
    return tuple(selected)


def _acroform(reader: PdfReader) -> DictionaryObject | None:
    root = reader.trailer["/Root"]
    form = root.get("/AcroForm") if isinstance(root, DictionaryObject) else None
    if isinstance(form, IndirectObject):
        form = form.get_object()
    return form if isinstance(form, DictionaryObject) else None


def _form_default_appearance(reader: PdfReader) -> PdfObject | None:
    form = _acroform(reader)
    return form.raw_get("/DA") if form is not None and "/DA" in form else None


def _inherited_default_appearance(reader: PdfReader, node: DictionaryObject) -> object | None:
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            break
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            break
        if "/DA" in parent:
            appearance: object = parent.raw_get("/DA")
            return appearance
        current = parent
    return _form_default_appearance(reader)


def _effective_default_appearance(reader: PdfReader, node: DictionaryObject) -> object:
    return node.raw_get("/DA") if "/DA" in node else _inherited_default_appearance(reader, node)


def _inherited_field_type(node: DictionaryObject) -> object | None:
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        if "/FT" in current:
            field_type: object = current.get("/FT")
            return field_type
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            break
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            break
        current = parent
    return None


def _transparent_annotation_color(
    before: DictionaryObject, after: DictionaryObject, name: str
) -> bool:
    original_color = before.raw_get(name)
    if not isinstance(original_color, ArrayObject) or original_color:
        return False
    updated_color = after.raw_get(name)
    if not isinstance(updated_color, ArrayObject) or updated_color:
        raise _fail("transparent annotation color changed")
    return True


def _check_annotation_color(
    before: DictionaryObject,
    after: DictionaryObject,
    name: str,
    operation: PaintOperation,
    readers: tuple[PdfReader, PdfReader],
) -> bool:
    if name == "/MK":
        return _check_widget_colors(before.raw_get(name), after.raw_get(name), operation)
    if name in ("/C", "/IC") and _transparent_annotation_color(before, after, name):
        return False
    if name == "/DA":
        try:
            original = parse_default_appearance(_effective_default_appearance(readers[0], before))
            updated = parse_default_appearance(_effective_default_appearance(readers[1], after))
        except ValueError as error:
            raise _fail("default appearance is unsupported") from error
        if (
            original.font_name != updated.font_name
            or original.font_size != updated.font_size
            or original.color_first != updated.color_first
        ):
            raise _fail("default appearance changed its font or instruction order")
        source, actual = original.color, updated.color
    else:
        source = _annotation_color(before.raw_get(name))
        actual = _annotation_color(after.raw_get(name))
    target = operation.apply(source)
    if target.family != actual.family or any(
        abs(x - y) > Decimal("0.000001")
        for x, y in zip(target.components, actual.components, strict=True)
    ):
        raise _fail("annotation color differs from the requested operation")
    return target != source


def _check_widget_colors(source: PdfObject, target: PdfObject, operation: PaintOperation) -> bool:
    if not isinstance(source, DictionaryObject) or not isinstance(target, DictionaryObject):
        raise _fail("widget appearance characteristics are not direct dictionaries")
    if set(source.keys()) != set(target.keys()):
        raise _fail("widget appearance characteristics keys changed")
    changed = False
    for name in ("/BC", "/BG"):
        if name not in source:
            continue
        original, updated = source.raw_get(name), target.raw_get(name)
        if isinstance(original, ArrayObject) and not original:
            if not isinstance(updated, ArrayObject) or updated:
                raise _fail("transparent widget color changed")
            continue
        before = _annotation_color(original)
        after = _annotation_color(updated)
        expected = operation.apply(before)
        if expected.family != after.family or any(
            abs(x - y) > Decimal("0.000001")
            for x, y in zip(expected.components, after.components, strict=True)
        ):
            raise _fail("widget color differs from the requested operation")
        changed |= expected != before
    return changed


def _check_field_parent(
    node: DictionaryObject, ref: ObjectRef
) -> tuple[ObjectRef, DictionaryObject]:
    parent_ref = node.raw_get("/Parent")
    if not isinstance(parent_ref, IndirectObject):
        raise _fail("widget parent must be indirect")
    parent = parent_ref.get_object()
    if not isinstance(parent, DictionaryObject):
        raise _fail("widget parent must be a field dictionary")
    if _annotation_has_dynamic_actions(parent):
        raise _fail("widget parent has dynamic actions")
    kids = parent.get("/Kids")
    if not isinstance(kids, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (ref.number, ref.generation)
        for item in kids
    ):
        raise _fail("widget is not registered in its parent field")
    return ObjectRef(parent_ref.idnum, parent_ref.generation), parent


def _check_field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    current, current_ref = node, ref
    seen = {ref}
    text_field = False
    for _ in range(_MAX_FIELD_DEPTH):
        field_type = current.get("/FT")
        if field_type not in (None, "/Tx"):
            raise _fail("widget field tree must be text")
        text_field |= field_type == "/Tx"
        if "/Parent" not in current:
            if not text_field:
                raise _fail("widget field tree has no text field type")
            return current_ref
        current_ref, parent = _check_field_parent(current, current_ref)
        if current_ref in seen:
            raise _fail("widget field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise _fail("widget field tree exceeds the supported depth")


def _check_widget_field(reader: PdfReader, node: DictionaryObject, ref: ObjectRef) -> None:
    root_ref = ref
    if "/Parent" in node:
        if _inherited_field_type(node) == "/Btn":
            root_ref, root = _check_button_root(node, ref)
            _check_qualified_button(root, node)
        else:
            root_ref = _check_field_root(node, ref)
    elif node.get("/FT") not in ("/Tx", "/Btn"):
        raise _fail("widget is not a merged text or button field")
    if "/Parent" not in node and node.get("/FT") == "/Btn":
        _check_qualified_button(node, node)
    form = _acroform(reader)
    if form is None or any(key in form for key in ("/XFA", "/AA", "/NeedAppearances")):
        raise _fail("widget AcroForm is not qualified")
    fields = form.get("/Fields")
    if not isinstance(fields, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (root_ref.number, root_ref.generation)
        for item in fields
    ):
        raise _fail("widget is not a root AcroForm field")


def _check_pushbutton_field(node: DictionaryObject) -> None:
    flags = node.raw_get("/Ff") if "/Ff" in node else None
    if (
        not isinstance(flags, NumberObject)
        or not int(flags) & _PUSHBUTTON_FLAG
        or int(flags) & _RADIO_FLAG
        or any(key in node for key in ("/V", "/DV", "/AS", "/DA"))
    ):
        raise _fail("widget button is not a qualified pushbutton")


def _check_qualified_button(root: DictionaryObject, widget: DictionaryObject) -> None:
    flags = root.raw_get("/Ff") if "/Ff" in root else None
    if not isinstance(flags, NumberObject) or int(flags) < 0:
        raise _fail("widget button flags are invalid")
    if int(flags) & _PUSHBUTTON_FLAG:
        _check_pushbutton_field(root)
        if widget is not root and any(key in widget for key in ("/V", "/DV", "/AS", "/DA")):
            raise _fail("widget pushbutton has a field state")
        return
    value = root.raw_get("/V") if "/V" in root else None
    state = widget.raw_get("/AS") if "/AS" in widget else None
    if (
        not isinstance(value, NameObject)
        or not isinstance(state, NameObject)
        or ("/DV" in root and not isinstance(root.raw_get("/DV"), NameObject))
        or (widget is not root and any(key in widget for key in ("/V", "/DV", "/Ff", "/DA")))
    ):
        raise _fail("widget button state is not qualified")
    if int(flags) & _RADIO_FLAG:
        if state not in ("/Off", value):
            raise _fail("widget radio state differs from its field value")
    elif state != value:
        raise _fail("widget checkbox state differs from its field value")


def _check_button_root(
    node: DictionaryObject, ref: ObjectRef
) -> tuple[ObjectRef, DictionaryObject]:
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if current.get("/FT") not in (None, "/Btn") or "/DA" in current:
            raise _fail("widget field tree is not a static button")
        if current is not node and any(key in current for key in ("/Subtype", "/AP")):
            raise _fail("widget button parent is not a plain field")
        if "/Parent" not in current:
            if current.get("/FT") != "/Btn":
                raise _fail("widget field tree has no button field type")
            return current_ref, current
        if "/Ff" in current or (
            current is not node and any(key in current for key in ("/V", "/DV", "/AS"))
        ):
            raise _fail("widget button intermediate field has state or flags")
        current_ref, parent = _check_field_parent(current, current_ref)
        if current_ref in seen:
            raise _fail("widget button field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise _fail("widget button field tree exceeds the supported depth")


def _annotation_has_dynamic_actions(annotation: DictionaryObject) -> bool:
    action = annotation.get("/A")
    return "/AA" in annotation or (
        isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript"
    )


def _expected_annotation_names(
    before: DictionaryObject,
    after: DictionaryObject,
    selected: tuple[str, ...],
    operation: PaintOperation,
    readers: tuple[PdfReader, PdfReader],
) -> set[str]:
    return {
        name
        for name in selected
        if _check_annotation_color(before, after, name, operation, readers)
    }


def _check_annotation_qualification(
    reader: PdfReader,
    annotation: AnnotationInventory,
    before: DictionaryObject,
) -> None:
    if "/AP" in before and annotation.subtype not in ("/Link", "/Square", "/Circle"):
        raise _fail("selected annotation color has an appearance")
    if _annotation_has_dynamic_actions(before):
        raise _fail("selected annotation color has dynamic actions")
    if annotation.subtype == "/FreeText" and any(key in before for key in ("/RC", "/DS")):
        raise _fail("selected annotation uses rich text")
    if annotation.subtype == "/Widget":
        _check_widget_field(reader, before, annotation.ref)


def _rich_text_field(node: DictionaryObject) -> bool:
    """Report whether a field or its ancestors take text style from rich text."""
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        flags = current.raw_get("/Ff") if "/Ff" in current else None
        if any(key in current for key in ("/RV", "/DS")) or (
            isinstance(flags, NumberObject) and int(flags) & _RICH_TEXT_FLAG
        ):
            return True
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            return False
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            return False
        current = parent
    return True


def _check_annotation(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    annotation: AnnotationInventory,
    plan: TransformPlan,
    revised: dict[ObjectRef, ObjectRevision],
) -> bool:
    selected = _selected_annotation_entries(annotation, plan, decoders[0].reader)
    if not selected or isinstance(plan.operation, Background):
        return False
    before = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoders[0].reader
    ).get_object()
    after = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoders[1].reader
    ).get_object()
    if not isinstance(before, DictionaryObject) or not isinstance(after, DictionaryObject):
        raise _fail("annotation is not a dictionary")
    _check_annotation_qualification(decoders[0].reader, annotation, before)
    if annotation.subtype == "/Widget" and "/DA" in selected and _rich_text_field(before):
        raise _fail("selected widget text uses rich text")
    expected_names = _expected_annotation_names(
        before, after, selected, plan.operation, (decoders[0].reader, decoders[1].reader)
    )
    if not expected_names:
        return False
    revision = revised.get(annotation.ref)
    if revision is None or {name for name, _ in revision.entries} != expected_names:
        raise _fail("annotation color revision is missing or has extra entries")
    return True


def _check_annotation_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
) -> tuple[set[ObjectRef], set[int]]:
    revised = {item.ref: item for item in plan.object_revisions}
    changed: set[ObjectRef] = set()
    affected: set[int] = set()
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            if _check_annotation(decoders, annotation, plan, revised):
                changed.add(annotation.ref)
                affected.add(page_index)
    return changed, affected


def _check_appearance_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
) -> tuple[set[ObjectRef], set[int]]:
    revised = {item.ref: item for item in plan.object_revisions}
    changed: set[ObjectRef] = set()
    affected: set[int] = set()
    if isinstance(plan.operation, Background) or not plan.selector.paths:
        return changed, affected
    roles = appearance_ref_roles(inventory)
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            for use in annotation.appearances:
                try:
                    program = qualified_appearance(decoders[0], annotation, use.stream, roles)
                except ValueError:
                    continue
                targets = tuple(plan.operation.apply(paint.color) for paint in program.paints)
                if all(
                    target == paint.color
                    for target, paint in zip(targets, program.paints, strict=True)
                ):
                    continue
                expected = program.render(targets)
                revision = revised.get(use.stream)
                if (
                    revision is None
                    or revision.entries
                    or revision.decoded != expected
                    or decoders[1].decode_stream(use.stream) != expected
                ):
                    raise _fail("annotation appearance color differs from operation")
                changed.add(use.stream)
                affected.add(page_index)
    return changed, affected


def _check_inline_pair(
    before: InlineImage,
    after: InlineImage,
    plan: TransformPlan,
    clear_codes: int,
    *,
    selected: bool,
) -> None:
    if (
        before.header != after.header
        or before.trailer != after.trailer
        or before.family != after.family
        or before.channels != after.channels
        or before.bits != after.bits
        or before.width != after.width
        or before.height != after.height
        or before.filters != after.filters
        or before.samples != after.samples
    ):
        raise _fail("inline image parameters changed")
    expected = before.data
    if plan.images == "recolor" and selected and not isinstance(plan.operation, Background):
        try:
            expected = recolor_inline_samples(
                before, plan.operation, max_lzw_clear_codes=clear_codes
            )
        except ValueError as error:
            raise _fail("inline image target is unsupported") from error
    if after.data != expected:
        raise _fail("inline image pixels differ from operation")


def _check_inline_images(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
    executed: set[ObjectRef],
    clear_codes: int,
) -> None:
    """Check every inline image; each one in an unprotected executed stream must be recolored."""
    direct_refs = {ref for page in inventory.page_contents for ref in page.streams}
    selected = executed | {revision.stream for revision in plan.revisions}
    refs = (
        direct_refs
        | {item.stream for item in inventory.resource_streams}
        | set(inventory.glyph_streams)
    )
    for ref in refs:
        _check_inline_stream(decoders, (ref, ref), plan, clear_codes, selected=ref in selected)
    for clone in plan.isolation.clones:
        _check_inline_stream(decoders, (clone.source, clone.new), plan, clear_codes, selected=True)


def _check_inline_stream(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    refs: tuple[ObjectRef, ObjectRef],
    plan: TransformPlan,
    clear_codes: int,
    *,
    selected: bool,
) -> None:
    source, candidate = refs
    try:
        original = scan_inline_images(
            decoders[0].decode_stream(source), max_lzw_clear_codes=clear_codes
        )
        updated = scan_inline_images(
            decoders[1].decode_stream(candidate), max_lzw_clear_codes=clear_codes
        )
    except ValueError as error:
        raise _fail("inline image syntax is unsupported") from error
    if len(original) != len(updated):
        raise _fail("inline image count changed")
    for before, after in zip(original, updated, strict=True):
        _check_inline_pair(before, after, plan, clear_codes, selected=selected)


def _check_contract(
    source: bytes, candidate: bytes, plan: TransformPlan, policy: InspectionPolicy
) -> None:
    inventories = (inspect_bytes(source, policy), inspect_bytes(candidate, policy))
    decoders = (
        IndependentContentDecoder(source, inventories[0], policy=policy),
        IndependentContentDecoder(candidate, inventories[1], policy=policy),
    )
    builders = (
        SpaceBuilder(decoders[0], plan.cmyk_profile),
        SpaceBuilder(decoders[1], plan.cmyk_profile),
    )
    changed = {revision.stream for revision in plan.revisions}
    changed_objects = {revision.ref for revision in plan.object_revisions}
    image_revisions = {
        revision.ref
        for revision in plan.object_revisions
        if _is_image_revision(decoders[0], revision.ref)
    }
    annotation_revisions, annotation_pages = _check_annotation_revisions(
        decoders, inventories[0], plan
    )
    appearance_revisions, appearance_pages = _check_appearance_revisions(
        decoders, inventories[0], plan
    )
    rebound = {update.page for update in plan.isolation.updates}
    canvases = {canvas.page: canvas for canvas in plan.canvases}
    tagged = inventories[0].catalog_features.structure_tree
    affected = []
    selected_shading_refs: set[ObjectRef] = set()
    originals: list[_PageModel] = []
    updates: list[_PageModel] = []
    backgrounds: list[int | None] = []
    # Canvas colors that a DefaultRGB space of the page remaps.
    remapped: list[tuple[DeviceSpace, tuple[int, int, int]]] = []
    for page_index in range(inventories[0].page_count):
        page = inventories[0].page_refs[page_index]
        geometry = inventories[0].page_geometry[page_index]
        canvas = canvases.get(page)
        original = _PageModel(decoders[0], builders[0], exact=True)
        original.run_page(inventories[0], page_index)
        kind, background = classify(original.marks, geometry)
        remapped.extend(
            _page_canvas(
                (decoders[1], builders[1]),
                page_index,
                canvas,
                geometry,
                _canvas_color(plan, kind),
                tagged=tagged,
            )
        )
        updated = _PageModel(decoders[1], builders[1], exact=False)
        updated.run_page(inventories[1], page_index, skip_canvas=canvas is not None)
        _compare_protected(original, updated, decoders)
        originals.append(original)
        updates.append(updated)
        backgrounds.append(background)
        streams = original.streams | original.protected
        shading_changed = _check_page_shadings(
            (original, updated), plan, decoders, (selected_shading_refs, changed_objects)
        )
        if (
            page in rebound
            or canvas is not None
            or changed & streams
            or shading_changed
            or image_revisions & original.images
            or page_index in annotation_pages
            or page_index in appearance_pages
        ):
            affected.append(page_index)
    screens = _Screens.load(
        builders,
        (originals, updates),
        policy,
        [(device, _canvas_components(color)) for device, color in remapped],
    )
    for device, color in remapped:
        shown = screens.screen(_Color("DeviceRGB", _canvas_components(color), device), 1)
        if not _same_color(
            shown, _Color("DeviceRGB", _canvas_components(color)), float(SCREEN_TOLERANCE)
        ):
            raise _fail("a default color space remaps the canvas color")
    for original, updated, background in zip(originals, updates, backgrounds, strict=True):
        _compare_page((original, updated), plan, background, screens)
    _check_inline_images(
        decoders,
        inventories[0],
        plan,
        set().union(*(model.streams for model in originals)),
        inline_clear_codes(policy.max_lzw_clear_codes),
    )
    _check_image_revisions(decoders, originals, inventories[0], plan, image_revisions)
    if not changed_objects <= (
        selected_shading_refs | image_revisions | annotation_revisions | appearance_revisions
    ):
        raise _fail("object revision is outside selected color surfaces")
    _check_calculator_revisions(plan, decoders)
    if plan.affected_pages != tuple(affected):
        raise _fail("affected page metadata differs from revised streams")


def verify_transform(
    source: bytes,
    candidate: bytes,
    plan: TransformPlan,
    *,
    policy: InspectionPolicy | None = None,
) -> VerificationReport:
    """Check a candidate against the plan's byte edits and the operation's color contract."""
    policy = policy or InspectionPolicy()
    if plan.rejected:
        raise VerificationError("a rejected plan cannot be verified", check="plan")
    digest = hashlib.sha256(source).hexdigest()
    if plan.input_sha256 != digest:
        raise VerificationError("plan input hash differs from source", check="plan")
    if plan.unchanged:
        if candidate != source:
            raise VerificationError("an unchanged plan requires identical bytes", check="plan")
        report = VerificationReport(digest, digest, (), original_prefix=True)
    else:
        report = verify_content_batch_candidate(
            source,
            candidate,
            plan.revisions,
            policy=policy,
            isolation=plan.isolation,
            canvases=plan.canvases,
            object_revisions=plan.object_revisions,
        )
    try:
        with parser_errors_as(_fail):
            _check_contract(source, candidate, plan, policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="paint_contract", code=error.code) from error
    return report
