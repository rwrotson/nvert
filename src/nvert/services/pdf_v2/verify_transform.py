import hashlib
import re
from collections.abc import Sequence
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

from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError, VerificationError, parser_errors_as
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.operations import (
    Background,
    Invert,
    PaintOperation,
    PaintSelector,
    SetColor,
)
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import (
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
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
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_WHITESPACE = b"\x00\t\n\f\r "
_DELIMITERS = _WHITESPACE + b"()<>[]{}/%"
_COMPONENTS = {"DeviceGray": 1, "DeviceRGB": 3}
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

type _Operation = tuple[list[PdfObject], bytes]
type _RawColorOp = tuple[bytes, tuple[Decimal | None, ...]]


@dataclass(frozen=True, slots=True)
class _Color:
    family: str
    components: tuple[Decimal, ...]


_BLACK = _Color("DeviceGray", (Decimal(0),))
# The color of the text that shows a Type 3 glyph, inside the glyph description.
_INHERITED = _Color("Inherited", ())


@dataclass(frozen=True, slots=True)
class _Paint:
    kind: str
    fill: _Color | None
    stroke: _Color | None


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


def _space(resources: DictionaryObject, name: PdfObject) -> str:
    if not isinstance(name, NameObject):
        raise _fail("color space operand is not a name")
    if name in {"/DeviceGray", "/DeviceRGB"}:
        return name[1:]
    value = _resource(resources, "/ColorSpace", name)
    if isinstance(value, ArrayObject) and len(value) == 1:
        value = value[0]
    if isinstance(value, NameObject) and value in {"/DeviceGray", "/DeviceRGB"}:
        return value[1:]
    raise _fail("verified page uses an unsupported color space")


def _set_color(
    state: _State,
    resources: DictionaryObject,
    operands: list[PdfObject],
    operator: bytes,
    raw: tuple[Decimal | None, ...] | None,
) -> None:
    stroke = operator[:1].isupper()
    current = state.stroke if stroke else state.fill
    lower = operator.lower()
    if lower == b"g":
        color = _Color("DeviceGray", _numbers(operands, 1, raw))
    elif lower == b"rg":
        color = _Color("DeviceRGB", _numbers(operands, 3, raw))
    elif lower == b"cs":
        if len(operands) != 1:
            raise _fail("color space operator has invalid operands")
        family = _space(resources, operands[0])
        color = _Color(family, (Decimal(0),) * _COMPONENTS[family])
    elif lower in {b"sc", b"scn"}:
        if current.family not in _COMPONENTS:
            raise _fail("glyph color uses the text color space")
        color = _Color(current.family, _numbers(operands, _COMPONENTS[current.family], raw))
    else:
        raise _fail("verified page uses DeviceCMYK")
    if stroke:
        state.stroke = color
    else:
        state.fill = color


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

    def __init__(self, decoder: IndependentContentDecoder, *, exact: bool) -> None:
        self._decoder = decoder
        self._exact = exact
        self.instructions: list[_Operation] = []
        self.paints: list[_Paint] = []
        self.streams: set[ObjectRef] = set()
        self.protected: set[ObjectRef] = set()
        self._active: list[ObjectRef] = []
        self._glyphs: dict[tuple[ObjectRef, int, int, bool], _GlyphUse] = {}
        self._masks: set[tuple[ObjectRef, int]] = set()
        self._fonts: list[DictionaryObject] = []
        self._next_invocation = 0
        self.marks = Marks()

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
        self._run(operations, decoded, _Scope(resources), _State())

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
                self.instructions.append((operands, operator))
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
        _set_color(state, scope.resources, operands, operator, raw)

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
        elif operator in _TEXT_SHOWS:
            self._show(scope, state, operands, operator)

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
    ) -> None:
        self.marks.marks.append(Mark(paint, kind, bounds, opaque, scope.glyph))
        if self.marks.first is not None:
            return
        fill = paint is not None and kind == "path_fill" and not scope.glyph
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
        """Record a paint; a glyph's channels that use the text colors belong to the text."""
        if fill == _INHERITED:
            scope.uses.fill = True
            fill = None
        if stroke == _INHERITED:
            scope.uses.stroke = True
            stroke = None
        if scope.protected or (fill is None and stroke is None):
            return
        self.paints.append(_Paint("text" if scope.glyph else kind, fill, stroke))
        self._mark(scope, state, len(self.paints) - 1, kind, bounds, single=single)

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


def _expected(
    color: _Color, kind: str, operation: PaintOperation, selector: PaintSelector
) -> _Color:
    if not selector.selects(kind):
        return color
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


def _same_color(actual: _Color | None, expected: _Color | None) -> bool:
    if actual is None or expected is None:
        return actual is expected
    return actual.family == expected.family and all(
        abs(float(a) - float(b)) <= _TOLERANCE
        for a, b in zip(actual.components, expected.components, strict=True)
    )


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
    original: _PageModel, candidate: _PageModel, plan: TransformPlan, background: int | None
) -> None:
    """Compare paints; the background operation changes only the proven background paint."""
    if candidate.instructions != original.instructions:
        raise _fail("non-color instructions differ")
    operation = plan.operation
    # Equal non-color instructions over unchanged resources yield the same paint uses.
    for index, (before, after) in enumerate(zip(original.paints, candidate.paints, strict=True)):
        for source, actual in ((before.fill, after.fill), (before.stroke, after.stroke)):
            if source is None:
                expected = None
            elif isinstance(operation, Background):
                expected = _target(source, operation.color) if index == background else source
            else:
                expected = _expected(source, before.kind, operation, plan.selector)
            if not _same_color(actual, expected):
                raise _fail("paint color differs from the requested operation")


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


def _compare_protected(
    original: _PageModel,
    candidate: _PageModel,
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
) -> None:
    if original.protected != candidate.protected:
        raise _fail("soft-mask content references differ")
    for ref in sorted(original.protected, key=lambda item: (item.number, item.generation)):
        if decoders[0].decode_stream(ref) != decoders[1].decode_stream(ref):
            raise _fail("soft-mask content changed")


def _check_contract(
    source: bytes, candidate: bytes, plan: TransformPlan, policy: InspectionPolicy
) -> None:
    inventories = (inspect_bytes(source, policy), inspect_bytes(candidate, policy))
    decoders = (
        IndependentContentDecoder(source, inventories[0], policy=policy),
        IndependentContentDecoder(candidate, inventories[1], policy=policy),
    )
    changed = {revision.stream for revision in plan.revisions}
    rebound = {update.page for update in plan.isolation.updates}
    canvases = {canvas.page: canvas for canvas in plan.canvases}
    tagged = inventories[0].catalog_features.structure_tree
    affected = []
    for page_index in range(inventories[0].page_count):
        page = inventories[0].page_refs[page_index]
        geometry = inventories[0].page_geometry[page_index]
        canvas = canvases.get(page)
        original = _PageModel(decoders[0], exact=True)
        original.run_page(inventories[0], page_index)
        kind, background = classify(original.marks, geometry)
        color = _canvas_color(plan, kind)
        if (canvas is None) != (color is None):
            raise _fail("canvas pages differ from the background classification")
        if canvas is not None and color is not None:
            _check_canvas(decoders[1], canvas, geometry, color, tagged=tagged)
        updated = _PageModel(decoders[1], exact=False)
        updated.run_page(inventories[1], page_index, skip_canvas=canvas is not None)
        _compare_page(original, updated, plan, background)
        _compare_protected(original, updated, decoders)
        streams = original.streams | original.protected
        if page in rebound or canvas is not None or changed & streams:
            affected.append(page_index)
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
        )
    try:
        with parser_errors_as(_fail):
            _check_contract(source, candidate, plan, policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="paint_contract", code=error.code) from error
    return report
