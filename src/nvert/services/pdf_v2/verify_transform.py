import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ContentStream,
    DictionaryObject,
    NameObject,
    NumberObject,
    PdfObject,
    read_object,
)

from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError, VerificationError, parser_errors_as
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.operations import Invert, PaintSelector, Replace
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import InspectionPolicy, VerificationReport
from nvert.services.pdf_v2.verify import verify_content_batch_candidate

# pypdf parses reals as floats; comparison allows the plan's six-place target encoding.
_TOLERANCE = 1e-6
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_WHITESPACE = b"\x00\t\n\f\r "
_DELIMITERS = _WHITESPACE + b"()<>[]{}/%"
_COMPONENTS = {"DeviceGray": 1, "DeviceRGB": 3}
_COLOR_OPERATORS = frozenset(
    {b"g", b"G", b"rg", b"RG", b"k", b"K", b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN"}
)
_STROKE_PAINTS = frozenset({b"S", b"s"})
_FILL_PAINTS = frozenset({b"f", b"F", b"f*"})
_BOTH_PAINTS = frozenset({b"B", b"B*", b"b", b"b*"})
_TEXT_SHOWS = frozenset({b"Tj", b"TJ", b"'", b'"'})

type _Operation = tuple[list[PdfObject], bytes]
type _RawColorOp = tuple[bytes, tuple[Decimal | None, ...]]


@dataclass(frozen=True, slots=True)
class _Color:
    family: str
    components: tuple[Decimal, ...]


_BLACK = _Color("DeviceGray", (Decimal(0),))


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


@dataclass(slots=True)
class _Page:
    """Collect the non-color instructions and paint colors of one page."""

    resources: DictionaryObject
    instructions: list[_Operation] = field(default_factory=list)
    paints: list[_Paint] = field(default_factory=list)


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
    page: _Page,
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
        family = _space(page.resources, operands[0])
        color = _Color(family, (Decimal(0),) * _COMPONENTS[family])
    elif lower in {b"sc", b"scn"}:
        color = _Color(current.family, _numbers(operands, _COMPONENTS[current.family], raw))
    else:
        raise _fail("verified page uses DeviceCMYK")
    if stroke:
        state.stroke = color
    else:
        state.fill = color


def _is_stencil(resources: DictionaryObject, operands: list[PdfObject]) -> bool:
    if len(operands) != 1:
        return False
    xobject = _resource(resources, "/XObject", operands[0])
    if not isinstance(xobject, DictionaryObject) or xobject.get("/Subtype") != "/Image":
        return False
    mask = xobject.get("/ImageMask")
    return isinstance(mask, BooleanObject) and bool(mask)


def _paint(state: _State, operands: list[PdfObject], operator: bytes, page: _Page) -> None:
    if operator in _STROKE_PAINTS:
        page.paints.append(_Paint("path_stroke", None, state.stroke))
    elif operator in _FILL_PAINTS:
        page.paints.append(_Paint("path_fill", state.fill, None))
    elif operator in _BOTH_PAINTS:
        page.paints.append(_Paint("path_fill_stroke", state.fill, state.stroke))
    elif operator in _TEXT_SHOWS:
        mode = state.render_mode
        fill = state.fill if mode in {0, 2, 4, 6} else None
        stroke = state.stroke if mode in {1, 2, 5, 6} else None
        if fill is not None or stroke is not None:
            page.paints.append(_Paint("text", fill, stroke))
    elif operator == b"Do" and _is_stencil(page.resources, operands):
        page.paints.append(_Paint("stencil_mask", state.fill, None))


def _exact_operands(
    raw_colors: list[_RawColorOp] | None, index: int, operator: bytes
) -> tuple[Decimal | None, ...] | None:
    if raw_colors is None:
        return None
    if index >= len(raw_colors) or raw_colors[index][0] != operator:
        raise _fail("raw color operators differ from parsed operations")
    return raw_colors[index][1]


def _interpret(
    operations: list[_Operation],
    resources: DictionaryObject,
    raw_colors: list[_RawColorOp] | None = None,
) -> _Page:
    """Model color state independently of the native interpreter."""
    page = _Page(resources)
    state = _State()
    stack: list[_State] = []
    color_index = 0
    for operands, operator in operations:
        if operator in _COLOR_OPERATORS:
            raw = _exact_operands(raw_colors, color_index, operator)
            color_index += 1
            _set_color(state, page, operands, operator, raw)
            continue
        page.instructions.append((operands, operator))
        if operator == b"q":
            stack.append(_State(state.fill, state.stroke, state.render_mode))
        elif operator == b"Q" and stack:
            state = stack.pop()
        elif operator == b"Tr" and len(operands) == 1 and isinstance(operands[0], NumberObject):
            state.render_mode = int(operands[0])
        else:
            _paint(state, operands, operator, page)
    if raw_colors is not None and color_index != len(raw_colors):
        raise _fail("raw color operators differ from parsed operations")
    return page


def _quantize(value: Decimal) -> int:
    numerator, denominator = min(max(value, Decimal(0)), Decimal(1)).as_integer_ratio()
    return (510 * numerator + denominator) // (2 * denominator)


def _srgb8(color: _Color) -> tuple[int, ...]:
    channels = tuple(_quantize(item) for item in color.components)
    return channels * 3 if color.family == "DeviceGray" else channels


def _expected(
    color: _Color, kind: str, operation: Invert | Replace, selector: PaintSelector
) -> _Color:
    if not selector.selects(kind):
        return color
    if isinstance(operation, Invert):
        return _Color(
            color.family,
            tuple(Decimal(1) - min(max(item, Decimal(0)), Decimal(1)) for item in color.components),
        )
    actual = _srgb8(color)
    if any(abs(a - b) > operation.tolerance for a, b in zip(actual, operation.source, strict=True)):
        return color
    red, green, blue = operation.target
    if color.family == "DeviceGray" and red == green == blue:
        return _Color("DeviceGray", (Decimal(red) / 255,))
    return _Color("DeviceRGB", tuple(Decimal(item) / 255 for item in (red, green, blue)))


def _same_color(actual: _Color | None, expected: _Color | None) -> bool:
    if actual is None or expected is None:
        return actual is expected
    return actual.family == expected.family and all(
        abs(float(a) - float(b)) <= _TOLERANCE
        for a, b in zip(actual.components, expected.components, strict=True)
    )


def _page_operations(
    reader: PdfReader, decoder: IndependentContentDecoder, page_index: int
) -> tuple[list[_Operation], bytes]:
    content = ContentStream(None, reader)
    decoded = b"\n".join(decoder.decode_page(page_index))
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


def _compare_page(original: _Page, candidate: _Page, plan: TransformPlan) -> None:
    if candidate.instructions != original.instructions:
        raise _fail("non-color instructions differ")
    # Equal non-color instructions over unchanged resources yield the same paint uses.
    for before, after in zip(original.paints, candidate.paints, strict=True):
        for source, actual in ((before.fill, after.fill), (before.stroke, after.stroke)):
            expected = (
                None
                if source is None
                else _expected(source, before.kind, plan.operation, plan.selector)
            )
            if not _same_color(actual, expected):
                raise _fail("paint color differs from the requested operation")


def _check_contract(
    source: bytes, candidate: bytes, plan: TransformPlan, policy: InspectionPolicy
) -> None:
    original_inventory = inspect_bytes(source, policy)
    candidate_inventory = inspect_bytes(candidate, policy)
    original = IndependentContentDecoder(source, original_inventory, policy=policy)
    edited = IndependentContentDecoder(candidate, candidate_inventory, policy=policy)
    for page_index in range(original_inventory.page_count):
        pages = []
        for source_page, decoder in enumerate((original, edited)):
            reader = decoder.reader
            resources = _dictionary(reader.pages[page_index].get("/Resources"))
            operations, decoded = _page_operations(reader, decoder, page_index)
            raw_colors = _raw_color_ops(decoded) if source_page == 0 else None
            pages.append(_interpret(operations, resources or DictionaryObject(), raw_colors))
        _compare_page(pages[0], pages[1], plan)
    changed = {revision.stream for revision in plan.revisions}
    affected = tuple(
        index
        for index, contents in enumerate(original_inventory.page_contents)
        if changed.intersection(contents.streams)
    )
    if plan.affected_pages != affected:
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
    if not plan.revisions:
        if candidate != source:
            raise VerificationError("an unchanged plan requires identical bytes", check="plan")
        report = VerificationReport(digest, digest, (), original_prefix=True)
    else:
        report = verify_content_batch_candidate(source, candidate, plan.revisions, policy=policy)
    try:
        with parser_errors_as(_fail):
            _check_contract(source, candidate, plan, policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="paint_contract", code=error.code) from error
    return report
