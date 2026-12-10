import hashlib
import logging
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from io import BytesIO
from pathlib import Path
from typing import Final, Literal, final

from nvert.services.pdf.annotations import AnnotationEdits, has_static_xfa, plan_annotations
from nvert.services.pdf.background import (
    PageBackground,
    canvas_failure,
    canvas_program,
    classify,
)
from nvert.services.pdf.blends import plan_blends
from nvert.services.pdf.colors import RGB8, ColorFamily, ColorValue, format_number, parse_number
from nvert.services.pdf.crypt import authenticate
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.errors import TRANSFER_FUNCTION_MESSAGE, InspectionError, RejectionCode
from nvert.services.pdf.images import ImageEdits, ImageFailure, plan_images
from nvert.services.pdf.inline_images import (
    InlineEdit,
    InlineEdits,
    InlineFailure,
    plan_inline_images,
)
from nvert.services.pdf.inspect import inspect_bytes, read_input_snapshot
from nvert.services.pdf.lexical import validate_span_bytes
from nvert.services.pdf.native import (
    NativeColorOp,
    NativeInterpretation,
    NativePage,
    NativePaint,
    NativeSpan,
    interpret_document,
)
from nvert.services.pdf.operations import (
    TEXT_KINDS,
    Background,
    ColorOperation,
    Invert,
    PaintOperation,
    PaintSelector,
    SetColor,
    TransformPolicy,
)
from nvert.services.pdf.plan_types import InvocationFrame, PlanBlocker, PlanCounts, TransformPlan
from nvert.services.pdf.profiles import ColorProfile, profile_of
from nvert.services.pdf.readers import strict_pyhanko_reader
from nvert.services.pdf.resolve import ColorResolver, numeric_spans, paint_target
from nvert.services.pdf.routing import PatchKey, RoutedPage, route_streams
from nvert.services.pdf.shadings import DirectShadingEdit, plan_shadings
from nvert.services.pdf.spaces import CMYK_FORMULA, CieSpec, Components, SpaceError
from nvert.services.pdf.types import (
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    PageCanvas,
    PageGeometry,
    ResourceIsolation,
)
from nvert.services.pdf.writer import (
    _dictionary_entries,
    _entry,
    _object_entries,
    _open_source,
    _owner_resources,
    _raw_dict,
    _raw_entries_at,
)

logger = logging.getLogger(__name__)

_CMYK_CHANNELS: Final[int] = 4

PLAN_SCHEMA_VERSION: Final[int] = 10
_INITIAL: Final[int] = -1
_EMPTY_SHA256: Final[str] = hashlib.sha256(b"").hexdigest()
_INHERITED: Final[int] = -2
_RESET_OPERATORS: Final[frozenset[str]] = frozenset({"cs", "CS"})
_DEVICE_SPACE_NAMES: Final[frozenset[bytes]] = frozenset({b"/DeviceGray", b"/DeviceRGB"})
_COMPONENT_OPERATORS: Final[frozenset[str]] = frozenset({"sc", "SC", "scn", "SCN"})
_FAMILIES: Final[Mapping[str, ColorFamily]] = {"DeviceGray": "DeviceGray", "DeviceRGB": "DeviceRGB"}
_WHITE: Final[RGB8] = (255, 255, 255)
_BLACK: Final[RGB8] = (0, 0, 0)
_ASSUMPTIONS: Final[Mapping[ColorFamily, str]] = {
    "DeviceGray": "DeviceGray is interpreted as neutral screen gray",
    "DeviceRGB": "DeviceRGB is interpreted as encoded sRGB",
}
_SPACE_ASSUMPTIONS: Final[Mapping[str, str]] = {
    "icc": "ICCBased colors are converted with Little CMS {version} to encoded sRGB, or to gray"
    " with the sRGB tone curve, using the relative colorimetric intent without black-point"
    " compensation",
    "cie": "CalGray, CalRGB, and Lab colors are converted with Little CMS {version} after a"
    " Bradford adaptation of their white point to D50, using the relative colorimetric intent",
    "colorant": "Separation and DeviceN colors are shown through their tint transforms and"
    " alternate spaces",
    "cmyk": "CMYK colors are converted with Little CMS {version} through their DefaultCMYK,"
    " embedded, output intent, or supplied profile, using the relative colorimetric intent"
    " without black-point compensation; overprint scopes keep them unchanged",
    "cmyk_formula": "DeviceCMYK colors without a source profile are converted with the ISO 32000"
    " DeviceCMYK to DeviceRGB formula; this approximates viewers that convert CMYK through a"
    " profile, which can show different colors",
}

type Channel = Literal["fill", "stroke"]
type _UseKey = tuple[Channel, int]


@final
@dataclass(frozen=True, slots=True)
class _Edit:
    occurrence: int
    stream: ObjectRef
    offset: int
    length: int
    source_sha256: str
    replacement: bytes
    sequence: int


@final
@dataclass(slots=True)
class _Tally:
    paints: int = 0
    paints_selected: int = 0
    paints_changed: int = 0
    operands_changed: int = 0
    instructions_replaced: int = 0
    insertions: int = 0
    images_skipped: int = 0
    text_paints_in_forms: int = 0
    families: set[ColorFamily] = field(default_factory=set)
    specs: set[CieSpec] = field(default_factory=set)
    colorants: bool = False


@final
@dataclass(slots=True)
class _Shared:
    """State that the page planners of one document share."""

    tally: _Tally
    colors: ColorResolver


def _ref(span: NativeSpan) -> ObjectRef:
    return ObjectRef(span.object_number, span.generation)


def _invocation_path(
    page: NativePage, span_index: int | None
) -> tuple[InvocationFrame, ...] | None:
    if span_index is None or span_index < 0:
        return None
    owner = next(
        (
            index
            for index in range(len(page.invocations) - 1, -1, -1)
            if page.invocations[index].owns(span_index)
        ),
        None,
    )
    if owner is None:
        return None
    frames: list[InvocationFrame] = []
    while owner:
        invocation = page.invocations[owner]
        frames.append(
            InvocationFrame(
                invocation.kind,
                ObjectRef(invocation.object_number, invocation.generation),
                page.spans[invocation.caller_span].offset if invocation.caller_span >= 0 else None,
            )
        )
        owner = invocation.parent
    return tuple(reversed(frames))


def _operand_components(page: NativePage, op: NativeColorOp) -> Components | None:
    try:
        return tuple(parse_number(page.spans[index].raw) for index in numeric_spans(op))
    except ValueError:
        return None


def _occurrences(page: NativePage) -> list[int]:
    """Number each executed stream: every page Contents stream, then every invocation."""
    result = []
    occurrence = -1
    for invocation in page.invocations:
        previous: tuple[int, int, int] | None = None
        for span in page.spans[invocation.first_span : invocation.end_span]:
            # A repeated stream starts again at offset 0 right after its own last span.
            if (
                previous is None
                or span.object_number != previous[0]
                or span.generation != previous[1]
                or (span.offset == 0 and previous[2] != 0)
            ):
                occurrence += 1
            result.append(occurrence)
            previous = (span.object_number, span.generation, span.offset + span.length)
    return result


def _instruction_text(spans: tuple[NativeSpan, ...], op: NativeColorOp) -> bytes:
    return b" ".join(
        [*(spans[index].raw for index in op.operand_spans), spans[op.operator_span].raw]
    )


def _initial_restore(channel: Channel) -> bytes:
    return b"0 G" if channel == "stroke" else b"0 g"


def _wrap(instruction: bytes) -> bytes:
    # Surrounding newlines keep inserted tokens separate from their neighbors.
    return b"\n" + instruction + b"\n"


@final
class _PagePlanner:
    """Plan the edits of one interpreted page."""

    def __init__(
        self,
        page: NativePage,
        operation: PaintOperation,
        selector: PaintSelector,
        shared: _Shared,
        only: frozenset[int] | None = None,
    ) -> None:
        self._page = page
        self._colors = shared.colors
        self._operation = operation
        self._selector = selector
        self._only = only
        self._tally = shared.tally
        self.occurrences = _occurrences(page)
        self.edits: list[_Edit] = []
        self.blockers: list[PlanBlocker] = []
        self._rejected_sources: set[int] = set()
        self._overprinted_sources: set[_UseKey] = set()
        # Channels and color spaces that later component operators reuse.
        self._dependents = frozenset(
            (op.target, op.space_source) for op in page.color_ops if op.op in _COMPONENT_OPERATORS
        )
        self._values = [self._value(number, op) for number, op in enumerate(page.color_ops)]

    def _block(self, code: RejectionCode, span: int | None, message: str) -> None:
        location = self._page.spans[span] if span is not None and span >= 0 else None
        self.blockers.append(
            PlanBlocker(
                code,
                self._page.page_index,
                _ref(location) if location is not None else None,
                location.offset if location is not None else None,
                message,
                _invocation_path(self._page, span),
            )
        )

    def _value(self, number: int, op: NativeColorOp) -> ColorValue | None:
        page = self._page.page_index
        if (
            op.op not in _RESET_OPERATORS
            and _operand_components(self._page, op) is None
            and not isinstance(self._colors.space(page, number), SpaceError)
        ):
            self._block(RejectionCode.INVALID_CONTENT, op.operator_span, "invalid color operand")
        return self._colors.value(self._page.page_index, number)

    def _source_value(self, source: int) -> ColorValue | None:
        if source == _INITIAL:
            return self._colors.value(self._page.page_index, _INITIAL)
        return self._values[source]

    def _setter(self, channel: Channel, target: ColorValue, invocation: int) -> bytes | None:
        """Return a g or rg setter for the target, encoded in any default space in scope."""
        operands = self._colors.device_operands(self._page.page_index, invocation, target)
        if operands is None:
            return None
        operator = b"g" if target.family == "DeviceGray" else b"rg"
        if channel == "stroke":
            operator = operator.upper()
        return b" ".join(format_number(item) for item in operands) + b" " + operator

    def _block_setter(self, span: int | None) -> None:
        self._block(
            RejectionCode.UNSUPPORTED_COLOR_CHANGE,
            span,
            "a default color space in scope cannot show the replacement",
        )

    def _overprinted(self, paint: NativePaint, channel: Channel, source: int) -> bool:
        """Report whether a paint overprints a colorant or CMYK color, which edits would alter."""
        enabled = paint.fill_overprint if channel == "fill" else paint.stroke_overprint
        return (
            enabled
            and source != _INITIAL
            and self._colors.overprint_sensitive(self._page.page_index, source)
        )

    def _add(self, span: int, *, after: bool, length: int, replacement: bytes) -> None:
        target = self._page.spans[span]
        offset = target.offset + target.length if after else target.offset
        raw = b"" if length == 0 else self._raw_range(span, length)
        self.edits.append(
            _Edit(
                self.occurrences[span],
                _ref(target),
                offset,
                len(raw),
                hashlib.sha256(raw).hexdigest(),
                replacement,
                len(self.edits),
            )
        )

    def add_inline_image(self, span: int, replacement: bytes) -> None:
        """Patch the exact lexical span of one qualified inline image."""
        self._add(span, after=False, length=1, replacement=replacement)

    def _raw_range(self, first: int, count: int) -> bytes:
        return b"".join(span.raw for span in self._page.spans[first : first + count])

    def _insert(self, span: int, instruction: bytes, *, after: bool) -> None:
        self._tally.insertions += 1
        self._add(span, after=after, length=0, replacement=_wrap(instruction))

    def _space_dependents(self, channel: Channel, source: int) -> bool:
        return (channel, source) in self._dependents

    def _same_stream(self, first: int, last: int) -> bool:
        return len({self.occurrences[i] for i in range(first, last + 1)}) == 1

    def _edit_initial(self, channel: Channel, target: ColorValue) -> bool:
        """Set the target before the page content in place of the initial black.

        Returns False when later components reuse the initial space, so only local edits fit.
        """
        encoded = self._colors.encode(self._page.page_index, _INITIAL, target)
        setter = self._setter(channel, target, 0)
        if setter is None:
            self._block_setter(None)
        elif encoded is None and self._space_dependents(channel, _INITIAL):
            return False
        else:
            self._insert(0, setter, after=False)
        return True

    def _needs_local_edit(self, channel: Channel, source: int, op: NativeColorOp) -> bool:
        """Report whether a device setter cannot replace the op in place.

        Later components may reuse its space, a component op cannot change the space, and an
        instruction split across streams cannot be replaced as one.
        """
        if self._space_dependents(channel, source):
            return True
        if op.op in _RESET_OPERATORS:
            return False
        return op.op in _COMPONENT_OPERATORS or not self._same_stream(
            op.first_span, op.operator_span
        )

    def _edit_source(self, channel: Channel, source: int, target: ColorValue) -> bool:
        """Edit the color op that defines a color, or block the change.

        Returns False when the op cannot change its space because later components reuse it;
        a setter and restore pair around each paint then expresses the change instead.
        """
        if source == _INITIAL:
            return self._edit_initial(channel, target)
        op = self._page.color_ops[source]
        if (channel, source) in self._overprinted_sources:
            self._block(
                RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                op.operator_span,
                "editing a colorant or CMYK color can change overprint",
            )
            return True
        encoded = self._colors.encode(self._page.page_index, source, target)
        if encoded is not None and op.op not in _RESET_OPERATORS:
            self._replace_operands(op, encoded)
            return True
        if encoded is not None:
            components = b" ".join(format_number(item) for item in encoded)
            operator = b" SC" if channel == "stroke" else b" sc"
            self._insert(op.operator_span, components + operator, after=True)
            return True
        setter = self._setter(channel, target, op.invocation)
        if setter is None:
            self._block_setter(op.operator_span)
        elif self._needs_local_edit(channel, source, op):
            return False
        elif op.op in _RESET_OPERATORS:
            self._insert(op.operator_span, setter, after=True)
        else:
            self._tally.instructions_replaced += 1
            length = op.operator_span - op.first_span + 1
            self._add(op.first_span, after=False, length=length, replacement=setter)
        return True

    def _replace_operands(self, op: NativeColorOp, components: Components) -> None:
        for span, component in zip(numeric_spans(op), components, strict=True):
            if parse_number(self._page.spans[span].raw) == component:
                continue
            self._tally.operands_changed += 1
            self._add(span, after=False, length=1, replacement=format_number(component))

    def _restore(self, channel: Channel, source: int) -> bytes:
        if source == _INITIAL:
            return _initial_restore(channel)
        op = self._page.color_ops[source]
        text = _instruction_text(self._page.spans, op)
        if op.op not in _COMPONENT_OPERATORS:
            return text
        if op.space_source == _INITIAL:
            space = _initial_restore(channel)
        else:
            space = _instruction_text(self._page.spans, self._page.color_ops[op.space_source])
        return space + b" " + text

    def _channels(self, paint: NativePaint) -> list[tuple[Channel, int]]:
        # A glyph channel that uses the showing text's color belongs to its type3_text paint.
        channels: list[tuple[Channel, int]] = []
        if paint.uses_fill and paint.fill_source != _INHERITED:
            channels.append(("fill", paint.fill_source))
        if paint.uses_stroke and paint.stroke_source != _INHERITED:
            channels.append(("stroke", paint.stroke_source))
        return channels

    def _role(self, paint: NativePaint) -> str:
        """Return the paint kind that selection uses; glyph paints are text."""
        if self._page.invocations[paint.invocation].kind == "type3_glyph":
            return "text"
        return paint.kind

    def _shading_channel(self, paint: NativePaint, source: int) -> bool:
        """Report whether a channel paints a shading pattern, which shading edits recolor."""
        if source < 0:
            return False
        op = self._page.color_ops[source]
        return op.family == "Pattern" and any(
            use.kind == "pattern"
            and use.operator_span == paint.operator_span
            and use.resource == op.resource
            for use in self._page.shadings
        )

    def _collect_channel(
        self,
        paint: NativePaint,
        key: _UseKey,
        selected: bool,
    ) -> tuple[ColorValue, ColorValue] | None:
        if selected:
            self._check_intent(paint, key[1])
            if self._overprinted(paint, *key):
                self._overprinted_sources.add(key)
        value = self._source_value(key[1])
        if selected and value is None:
            self._block_rejected_profile(key[1])
        if not selected or value is None:
            return None
        self._record_space(key[1], value)
        space = self._colors.space(self._page.page_index, key[1])
        target = (
            self._operation.apply(value)
            if isinstance(space, SpaceError)
            else paint_target(self._operation, value, space)
        )
        return (value, target) if target != value else None

    def _collect(
        self,
    ) -> tuple[dict[_UseKey, list[tuple[int, bool]]], dict[_UseKey, tuple[ColorValue, ColorValue]]]:
        """Group paint uses by their defining color and find the colors that change."""
        groups: dict[_UseKey, list[tuple[int, bool]]] = defaultdict(list)
        changes: dict[_UseKey, tuple[ColorValue, ColorValue]] = {}
        changed_paints: set[int] = set()
        transfer_reported = False
        for index, paint in enumerate(self._page.paints):
            # A stroke may still change where only the fill paints a shading pattern.
            channels = [
                key for key in self._channels(paint) if not self._shading_channel(paint, key[1])
            ]
            if not channels and self._channels(paint):
                continue
            self._tally.paints += 1
            selected = self._selector.selects(self._role(paint)) and (
                self._only is None or index in self._only
            )
            self._tally.paints_selected += selected
            if selected and paint.transfer_function and not transfer_reported:
                self._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                    paint.operator_span,
                    TRANSFER_FUNCTION_MESSAGE,
                )
                transfer_reported = True
            for key in channels:
                groups[key].append((index, selected))
                change = self._collect_channel(paint, key, selected)
                if change is not None:
                    changes[key] = change
                    changed_paints.add(index)
        self._tally.paints_changed += len(changed_paints)
        return groups, changes

    def _check_intent(self, paint: NativePaint, source: int) -> None:
        """Block conversions that the paint's rendering intent would make differ."""
        specs = self._colors.specs(self._page.page_index, source)
        if paint.intent == "RelativeColorimetric" or not specs:
            return
        absolute = paint.intent == "AbsoluteColorimetric"
        # CMYK profiles are LUTs whose intents differ; the CMYK formula has no intent.
        lut = any(spec.kind == "icc" and spec.channels == _CMYK_CHANNELS for spec in specs)
        if absolute or lut:
            self._block(
                RejectionCode.UNSUPPORTED_COLOR_SPACE,
                paint.operator_span,
                f"converted color under the {paint.intent} intent",
            )

    def _record_space(self, source: int, value: ColorValue) -> None:
        page = self._page.page_index
        specs = self._colors.specs(page, source)
        if not specs:
            self._tally.families.add(value.family)
        self._tally.specs.update(specs)
        self._tally.colorants = self._tally.colorants or self._colors.colorant(page, source)

    def _block_rejected_profile(self, source: int) -> None:
        """Block, once per color op, selected paints whose color has no screen color."""
        rejection = self._colors.rejection(self._page.page_index, source)
        if rejection is not None and source not in self._rejected_sources:
            self._rejected_sources.add(source)
            span = None if source == _INITIAL else self._page.color_ops[source].operator_span
            self._block(rejection.code, span, rejection.message)

    def plan(self) -> None:
        """Plan source edits first, then local set and restore pairs in content order."""
        groups, changes = self._collect()
        local: dict[int, list[tuple[Channel, int, ColorValue]]] = defaultdict(list)
        for (channel, source), (_, target) in changes.items():
            uses = groups[(channel, source)]
            local_initial_uses: list[tuple[int, bool]] = []
            if source == _INITIAL:
                uses, local_initial_uses = self._partition_initial_uses(uses)
            # A source that only local edits can change keeps its uses for them.
            if (
                uses
                and all(selected for _, selected in uses)
                and self._edit_source(channel, source, target)
            ):
                uses = []
            for index, selected in (*uses, *local_initial_uses):
                if selected:
                    local[index].append((channel, source, target))
        for index in sorted(local):
            self._local_edit(self._page.paints[index], local[index])

    def _partition_initial_uses(
        self, uses: list[tuple[int, bool]]
    ) -> tuple[list[tuple[int, bool]], list[tuple[int, bool]]]:
        # A pattern cell or annotation appearance starts with its own initial color, which
        # only a local pair sets.
        page_uses: list[tuple[int, bool]] = []
        local_uses: list[tuple[int, bool]] = []
        for use in uses:
            if self._own_initial(use[0]):
                local_uses.append(use)
            else:
                page_uses.append(use)
        return page_uses, local_uses

    def _own_initial(self, paint: int) -> bool:
        index = self._page.paints[paint].invocation
        if self._page.invocations[index].annotation:
            return True
        # A Form inside a colored pattern cell inherits the cell's initial color, not the page's.
        while index >= 0:
            invocation = self._page.invocations[index]
            if invocation.kind == "pattern":
                return True
            index = invocation.parent
        return False

    def _named_restore(self, source: int) -> int | None:
        """Return the invocation whose resources a restore's color-space name refers to."""
        if source == _INITIAL:
            return None
        op = self._page.color_ops[source]
        if op.op in _COMPONENT_OPERATORS and op.space_source != _INITIAL:
            op = self._page.color_ops[op.space_source]
        if op.op in _RESET_OPERATORS and op.resource not in _DEVICE_SPACE_NAMES:
            return op.invocation
        return None

    def _local_edit(
        self, paint: NativePaint, changes: list[tuple[Channel, int, ColorValue]]
    ) -> None:
        for channel, source, _ in changes:
            # A resource name can mean another color space, or nothing, in the paint's own
            # resources, such as a Form whose components use a space its caller selected.
            named = self._named_restore(source)
            if named is not None and named != paint.invocation:
                self._block(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    paint.operator_span,
                    "restoring the color would name a resource of another invocation",
                )
                return
            if not self._restorable(source, paint.invocation):
                self._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                    paint.operator_span,
                    "restoring the color would select another default color space",
                )
                return
            if source != _INITIAL and self._page.color_ops[source].family == "Pattern":
                self._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                    paint.operator_span,
                    "a solid setter would replace the pattern of this paint",
                )
                return
            if self._overprinted(paint, channel, source):
                self._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                    paint.operator_span,
                    "editing a colorant or CMYK color can change overprint",
                )
                return
        setters = [
            self._setter(channel, target, paint.invocation) for channel, _, target in changes
        ]
        if any(setter is None for setter in setters):
            self._block_setter(paint.operator_span)
            return
        restores = b" ".join(self._restore(channel, source) for channel, source, _ in changes)
        self._insert(paint.start_span, b" ".join(item for item in setters if item), after=False)
        self._insert(paint.operator_span, restores, after=True)

    def _restorable(self, source: int, invocation: int) -> bool:
        """Report whether re-emitting a device color selects the same default space."""
        page = self._page.page_index
        space_op = source
        if source != _INITIAL:
            op = self._page.color_ops[source]
            space_op = op.space_source if op.op in _COMPONENT_OPERATORS else source
        if space_op == _INITIAL:
            return self._colors.initial_restorable(page, invocation)
        op = self._page.color_ops[space_op]
        if op.op in _RESET_OPERATORS and op.resource not in _DEVICE_SPACE_NAMES:
            return True
        return self._colors.same_device_scope(page, op.invocation, invocation)


def _text_paints_in_forms(page: NativePage) -> int:
    return sum(
        paint.kind in TEXT_KINDS and page.invocations[paint.invocation].kind == "form"
        for paint in page.paints
    )


def _page_blockers(page: NativePage) -> list[PlanBlocker]:
    blockers = []
    for blocker in page.blockers:
        span = page.spans[blocker.span] if blocker.span >= 0 else None
        blockers.append(
            PlanBlocker(
                RejectionCode(blocker.code),
                page.page_index,
                _ref(span) if span is not None else None,
                span.offset if span is not None else None,
                blocker.message,
                _invocation_path(page, blocker.span),
            )
        )
    return blockers


def _requires_password(source: bytes, password: str) -> bool:
    # The strict reader may need the supplied password to check higher-generation objects.
    with BytesIO(source) as stream:
        reader, _ = strict_pyhanko_reader(stream, password)
        try:
            authenticate(reader, "")
        except InspectionError as error:
            if error.code == RejectionCode.UNSUPPORTED_ENCRYPTION:
                return True
            raise
    return False


def _input_blockers(
    source: bytes, inventory: DocumentInventory, policy: TransformPolicy
) -> list[PlanBlocker]:
    blockers = []
    seen: set[ObjectRef] = set()
    for page in inventory.page_refs:
        if page in seen:
            # A page tree node has one /Parent; a repeated page cannot be edited per page.
            blockers.append(
                PlanBlocker(
                    RejectionCode.MALFORMED_INPUT,
                    None,
                    page,
                    None,
                    "page object repeats in the page tree",
                )
            )
        seen.add(page)
    password = policy.inspection.password
    if inventory.encrypted and password and _requires_password(source, password):
        blockers.append(
            PlanBlocker(
                RejectionCode.UNSUPPORTED_ENCRYPTION,
                None,
                None,
                None,
                "native interpretation does not open password-protected input",
            )
        )
    return blockers


def _page_object_uses(page: NativePage) -> set[ObjectRef]:
    """Return the images, shadings, patterns, and blend states that one page uses."""
    uses = {
        ObjectRef(image.object_number, image.generation)
        for image in page.images
        if image.object_number
    }
    for use in page.shadings:
        uses.add(ObjectRef(*use.shading))
        if use.pattern is not None:
            uses.add(ObjectRef(*use.pattern))
    for blend in page.blends:
        owner = page.invocations[blend.invocation]
        uses.add(
            ObjectRef(*blend.state)
            if blend.state is not None
            else ObjectRef(owner.object_number, owner.generation)
        )
    return uses


def _unselected_uses(
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    selected: frozenset[int],
) -> set[ObjectRef]:
    unselected_uses: set[ObjectRef] = set()
    for page in pages:
        if page.page_index in selected:
            continue
        unselected_uses.update(_page_object_uses(page))
    for page_index, annotations in enumerate(inventory.page_annotations):
        if page_index in selected:
            continue
        for annotation in annotations.annotations:
            unselected_uses.add(annotation.ref)
            unselected_uses.update(use.stream for use in annotation.appearances)
    return unselected_uses


def _selection_blockers(
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    selected: frozenset[int],
    revisions: tuple[ObjectRevision, ...],
    shading_revisions: tuple[ObjectRevision, ...],
) -> list[PlanBlocker]:
    """Reject direct object edits with uses outside the selected pages."""
    if len(selected) == inventory.page_count or not revisions:
        return []
    revised = {item.ref for item in revisions}
    unselected_uses = _unselected_uses(inventory, pages, selected)
    # Function objects can also be reached through color spaces outside shading uses.
    unselected_uses.update(item.ref for item in shading_revisions)
    return [
        PlanBlocker(
            RejectionCode.UNSAFE_RESOURCE_ISOLATION,
            None,
            ref,
            None,
            "revised object may affect an unselected page",
        )
        for ref in sorted(
            revised & unselected_uses, key=lambda item: (item.number, item.generation)
        )
    ]


def _merge(edits: list[_Edit]) -> tuple[PatchKey, ...]:
    """Combine insertions and a replacement that share an offset into one patch."""
    by_offset: dict[int, list[_Edit]] = defaultdict(list)
    for edit in sorted(edits, key=lambda item: (item.offset, item.length != 0, item.sequence)):
        by_offset[edit.offset].append(edit)
    patches = []
    for offset, group in sorted(by_offset.items()):
        replacements = [edit for edit in group if edit.length]
        if len(replacements) > 1:
            raise InspectionError(RejectionCode.INVALID_PLAN, "overlapping planned replacements")
        replacement = replacements[0] if replacements else None
        text = b"".join(edit.replacement for edit in group)
        length = replacement.length if replacement else 0
        sha = replacement.source_sha256 if replacement else _EMPTY_SHA256
        patches.append((offset, length, sha, text))
    return tuple(patches)


def _routed_page(page: NativePage, edits: list[_Edit], occurrences: list[int]) -> RoutedPage:
    # Occurrences are numbered in span order, so each one is a contiguous span range.
    streams: dict[int, tuple[ObjectRef, int, int]] = {}
    first = 0
    for index in range(1, len(occurrences) + 1):
        if index == len(occurrences) or occurrences[index] != occurrences[first]:
            streams[occurrences[first]] = (_ref(page.spans[first]), first, index)
            first = index
    by_occurrence: dict[int, list[_Edit]] = defaultdict(list)
    for edit in edits:
        by_occurrence[edit.occurrence].append(edit)
    return RoutedPage(
        page,
        tuple(occurrences),
        streams,
        {occurrence: frozenset(_merge(items)) for occurrence, items in by_occurrence.items()},
    )


def plan_transform(
    source: Path, operation: ColorOperation, policy: TransformPolicy | None = None
) -> TransformPlan:
    """Plan a color transformation of a PDF file without writing output."""
    selected = policy or TransformPolicy()
    return plan_bytes(read_input_snapshot(source, selected.inspection), operation, selected)


def plan_transform_with_inventory(
    source: Path,
    operation: ColorOperation,
    inspection: InspectionPolicy,
    *,
    policy_for_pages: Callable[[int], TransformPolicy],
) -> tuple[TransformPlan, DocumentInventory]:
    """Resolve the page selection and plan from one inventoried file snapshot."""
    snapshot = read_input_snapshot(source, inspection)
    inventory = inspect_bytes(snapshot, inspection)
    policy = replace(policy_for_pages(inventory.page_count), inspection=inspection)
    return _plan_prepared(snapshot, operation, policy, _PreparedSource(inventory)), inventory


@final
@dataclass(slots=True)
class _Pages:
    """Plan pages in order and collect what routing and canvas allocation consume."""

    inventory: DocumentInventory
    operation: ColorOperation
    policy: TransformPolicy
    tally: _Tally
    colors: ColorResolver
    routed: list[RoutedPage] = field(default_factory=list)
    blockers: list[PlanBlocker] = field(default_factory=list)
    backgrounds: list[PageBackground] = field(default_factory=list)
    # Page indexes and canvas programs, in page order.
    canvases: list[tuple[int, bytes]] = field(default_factory=list)
    backgrounds_recolored: int = 0
    inline_edits: dict[int, tuple[InlineEdit, ...]] = field(default_factory=dict)

    def add(self, page: NativePage) -> None:
        """Plan one page's paint edits and background."""
        tally = self.tally
        if self.policy.images == "skip":
            tally.images_skipped += page.images_skipped
        tally.text_paints_in_forms += _text_paints_in_forms(page)
        geometry = self.inventory.page_geometry[page.page_index]
        background = classify(page, geometry)
        self.backgrounds.append(background)
        page_blockers = _page_blockers(page)
        planner, canvas = _page_planner(
            page, background, self.operation, self.policy.selector, _Shared(tally, self.colors)
        )
        changed = tally.paints_changed
        if self.policy.images == "recolor" and not isinstance(self.operation, Background):
            image = next((item for item in page.images if item.transfer_function), None)
            if image is not None:
                planner._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                    image.operator_span,
                    TRANSFER_FUNCTION_MESSAGE,
                )
        if not page_blockers:
            planner.plan()
            for edit in self.inline_edits.get(page.page_index, ()):
                planner.add_inline_image(edit.span_index, edit.replacement)
        recolors = isinstance(self.operation, Background) and tally.paints_changed > changed
        self.backgrounds_recolored += recolors
        self.blockers.extend(page_blockers)
        self.blockers.extend(planner.blockers)
        if isinstance(self.operation, Background) and background.kind == "ambiguous":
            self.blockers.append(_background_blocker(page, background, background.reason))
        elif canvas is not None:
            self._add_canvas(page, background, geometry, canvas)
        self.routed.append(_routed_page(page, planner.edits, planner.occurrences))

    def _add_canvas(
        self,
        page: NativePage,
        background: PageBackground,
        geometry: PageGeometry | None,
        color: RGB8,
    ) -> None:
        failure = canvas_failure(geometry, color)
        target = ColorValue.from_rgb8(color, "DeviceRGB")
        if failure is None and (
            self.colors.device_operands(page.page_index, 0, target) != target.components
        ):
            failure = "a default color space would remap the canvas color"
        if failure is not None or geometry is None:
            self.blockers.append(_background_blocker(page, background, failure or ""))
            return
        tagged = self.inventory.catalog_features.structure_tree
        self.canvases.append((page.page_index, canvas_program(geometry, color, tagged=tagged)))


def _object_blockers(
    images: ImageEdits, inline: InlineEdits, annotations: AnnotationEdits
) -> list[PlanBlocker]:
    """Report image, inline image, and annotation failures as plan blockers."""
    failures: list[ImageFailure | InlineFailure] = [*images.failures, *inline.failures]
    blockers = [
        PlanBlocker(
            RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM,
            item.page_index,
            item.ref,
            item.offset,
            item.message,
        )
        for item in failures
    ]
    blockers.extend(
        PlanBlocker(
            RejectionCode.UNSUPPORTED_ANNOTATION_COLOR,
            item.page_index,
            item.ref,
            None,
            item.message,
        )
        for item in annotations.failures
    )
    return blockers


def _located_blocker(
    pages: tuple[NativePage, ...],
    code: RejectionCode,
    page_index: int | None,
    span_index: int | None,
    message: str,
) -> PlanBlocker:
    """Locate a blocker at a native span when the page and span are known."""
    if page_index is None or span_index is None:
        return PlanBlocker(code, page_index, None, None, message)
    page = pages[page_index]
    span = page.spans[span_index]
    return PlanBlocker(
        code, page_index, _ref(span), span.offset, message, _invocation_path(page, span_index)
    )


def _background_blocker(page: NativePage, background: PageBackground, message: str) -> PlanBlocker:
    span = page.spans[background.span] if background.span is not None else None
    return PlanBlocker(
        RejectionCode.AMBIGUOUS_BACKGROUND,
        page.page_index,
        _ref(span) if span is not None else None,
        span.offset if span is not None else None,
        message,
        _invocation_path(page, background.span),
    )


def _page_planner(
    page: NativePage,
    background: PageBackground,
    operation: ColorOperation,
    selector: PaintSelector,
    shared: _Shared,
) -> tuple[_PagePlanner, RGB8 | None]:
    """Return the page's paint planner and the canvas color it needs, if any."""
    target = _paint_operation(operation)
    if isinstance(operation, Background):
        if background.kind == "explicit" and background.paint is not None:
            only = frozenset({background.paint})
            return _PagePlanner(page, target, PaintSelector(), shared, only), None
        return _PagePlanner(page, target, PaintSelector(), shared, frozenset()), operation.color
    canvas = (
        isinstance(operation, Invert)
        and operation.canvas == "invert"
        and background.kind != "explicit"
    )
    return _PagePlanner(page, target, selector, shared), _BLACK if canvas else None


def _paint_operation(operation: ColorOperation) -> PaintOperation:
    """Return the operation that maps each selected paint color."""
    return SetColor(operation.color) if isinstance(operation, Background) else operation


def _color_resolver(
    decoder: IndependentContentDecoder,
    policy: TransformPolicy,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
) -> ColorResolver:
    """Resolve every color op of the pages through an independent reader."""
    canvas = (
        operation.color
        if isinstance(operation, Background)
        else _BLACK
        if isinstance(operation, Invert) and operation.canvas == "invert"
        else None
    )
    return ColorResolver.build(
        decoder,
        pages,
        policy.inspection,
        _paint_operation(operation),
        canvas=None if canvas is None else ColorValue.from_rgb8(canvas, "DeviceRGB"),
        cmyk_profile=policy.cmyk_profile,
        cmyk_conversion=policy.cmyk_conversion,
    )


def _allocate_canvases(
    inventory: DocumentInventory, isolation: ResourceIsolation, programs: list[tuple[int, bytes]]
) -> tuple[PageCanvas, ...]:
    """Number canvas streams after the isolation objects, in page order."""
    first = inventory.next_object_number + len(isolation.new_refs)
    return tuple(
        PageCanvas(inventory.page_refs[page_index], ObjectRef(first + offset, 0), content)
        for offset, (page_index, content) in enumerate(programs)
    )


def _space_kinds(tally: _Tally) -> list[str]:
    kinds = []
    if any(spec.kind == "icc" for spec in tally.specs):
        kinds.append("icc")
    if any(spec.kind not in ("icc", "cmyk_formula") for spec in tally.specs):
        kinds.append("cie")
    if tally.colorants:
        kinds.append("colorant")
    if any(spec.kind == "icc" and spec.channels == _CMYK_CHANNELS for spec in tally.specs):
        kinds.append("cmyk")
    if CMYK_FORMULA in tally.specs:
        kinds.append("cmyk_formula")
    return kinds


def _profiles(specs: set[CieSpec]) -> tuple[ColorProfile, ...]:
    profiles = {profile for spec in specs if (profile := profile_of(spec)) is not None}
    return tuple(sorted(profiles, key=lambda item: (item.stream.number, item.stream.generation)))


def _selected_pages(
    inventory: DocumentInventory, policy: TransformPolicy
) -> tuple[tuple[int, ...], frozenset[int]]:
    """Return validated zero-based pages for one input snapshot."""
    selected = policy.pages or tuple(range(inventory.page_count))
    if selected and selected[-1] >= inventory.page_count:
        raise InspectionError(
            RejectionCode.INVALID_PLAN, "selected page exceeds document page count"
        )
    return selected, frozenset(selected)


def _independent_decoder(
    source: bytes,
    inventory: DocumentInventory,
    policy: TransformPolicy,
    pages: tuple[NativePage, ...],
) -> IndependentContentDecoder:
    """Open the strict decoder and reject streams that only libqpdf's recovery can read."""
    decoder = IndependentContentDecoder(source, inventory, policy=policy.inspection)
    # The verifier models every page, so an unselected page cannot be skipped here.
    # Native spans must also carry the bytes the writer and verifier decode independently.
    invoked: dict[ObjectRef, list[tuple[NativePage, int]]] = defaultdict(list)
    for page in pages:
        streams = inventory.page_contents[page.page_index].streams
        decoded = dict(zip(streams, decoder.decode_page(page.page_index), strict=True))
        validate_span_bytes(page.spans[: page.invocations[0].span_count], decoded)
        for index, invocation in enumerate(page.invocations[1:], start=1):
            ref = ObjectRef(invocation.object_number, invocation.generation)
            invoked[ref].append((page, index))
    for ref, uses in invoked.items():
        stream = {ref: decoder.decode_stream(ref)}
        for page, index in uses:
            invocation = page.invocations[index]
            validate_span_bytes(page.spans[invocation.first_span : invocation.end_span], stream)
    return decoder


def _selected_native_pages(
    pages: tuple[NativePage, ...], selected: frozenset[int]
) -> tuple[NativePage, ...]:
    return tuple(page for page in pages if page.page_index in selected)


def _plan_selected_pages(
    pages: _Pages,
    native_pages: tuple[NativePage, ...],
    selected: frozenset[int],
    direct: tuple[DirectShadingEdit, ...],
) -> None:
    for page in native_pages:
        if page.page_index in selected:
            pages.add(page)
        else:
            pages.routed.append(_routed_page(page, [], _occurrences(page)))
    _attach_direct_shadings(pages, direct)


@final
@dataclass(slots=True)
class _PreparedSource:
    inventory: DocumentInventory
    native: NativeInterpretation | None = None
    decoder: IndependentContentDecoder | None = None

    def interpretation(self, source: bytes, policy: TransformPolicy) -> NativeInterpretation:
        """Interpret the immutable source once across partial planning rounds."""
        if self.native is None:
            self.native = interpret_document(source, self.inventory, policy)
        return self.native

    def content_decoder(self, source: bytes, policy: TransformPolicy) -> IndependentContentDecoder:
        """Check and open source streams once across partial planning rounds."""
        if self.decoder is None:
            native = self.interpretation(source, policy)
            self.decoder = _independent_decoder(source, self.inventory, policy, native.pages)
        return self.decoder


def _attach_direct_shadings(pages: _Pages, edits: tuple[DirectShadingEdit, ...]) -> None:
    """Attach direct shading copies to their resource scopes before routing."""
    by_page: dict[int, dict[int, list[tuple[str, bytes]]]] = defaultdict(lambda: defaultdict(list))
    for edit in edits:
        by_page[edit.page_index][edit.invocation].append((edit.name, edit.value))
    pages.routed = [
        replace(
            routed,
            shadings={
                index: tuple(sorted(bindings))
                for index, bindings in by_page[routed.page.page_index].items()
            },
        )
        for routed in pages.routed
    ]


def _appearance_uses(native: NativeInterpretation) -> dict[ObjectRef, set[tuple[int, int]]]:
    """Index each appearance invocation across the complete document."""
    appearances: dict[ObjectRef, set[tuple[int, int]]] = defaultdict(set)
    for page in native.pages:
        for index, invocation in enumerate(page.invocations):
            if invocation.kind == "appearance":
                appearances[ObjectRef(invocation.object_number, invocation.generation)].add(
                    (page.page_index, index)
                )
    return appearances


def _appearance_shadings(
    source: bytes,
    inventory: DocumentInventory,
    policy: TransformPolicy,
    native: NativeInterpretation,
    edits: tuple[DirectShadingEdit, ...],
) -> tuple[tuple[DirectShadingEdit, ...], tuple[ObjectRevision, ...], tuple[PlanBlocker, ...]]:
    """Revise direct shading resources of appearances used only by selected invocations."""
    appearances = _appearance_uses(native)
    grouped: dict[ObjectRef, dict[str, bytes]] = defaultdict(dict)
    chosen: dict[ObjectRef, set[tuple[int, int]]] = defaultdict(set)
    remaining = []
    for edit in edits:
        invocation = native.pages[edit.page_index].invocations[edit.invocation]
        if invocation.kind != "appearance":
            remaining.append(edit)
            continue
        ref = ObjectRef(invocation.object_number, invocation.generation)
        grouped[ref][edit.name] = edit.value
        chosen[ref].add((edit.page_index, edit.invocation))
    blockers = tuple(
        PlanBlocker(
            RejectionCode.UNSAFE_RESOURCE_ISOLATION,
            None,
            ref,
            None,
            "appearance shading is also used outside selected content",
        )
        for ref in grouped
        if chosen[ref] != appearances[ref]
    )
    if blockers or not grouped:
        return tuple(remaining), (), blockers
    snapshot = _open_source(source, inventory.input_sha256, policy.inspection)
    revisions = []
    for ref, bindings in grouped.items():
        stream = _object_entries(snapshot, ref)
        raw = _entry(stream, "/Resources")
        if raw is None:
            raise ValueError("appearance has no resources")
        resources = _owner_resources(snapshot, ref)
        shading = _entry(resources, "/Shading")
        if shading is None:
            raise ValueError("appearance has no shading resources")
        names = _dictionary_entries(snapshot, shading, 0)
        changed = _raw_dict(resources, {"/Shading": _raw_dict(names, bindings)})
        revisions.append(ObjectRevision(ref, (("/Resources", changed),)))
    return tuple(remaining), tuple(revisions), ()


def _merge_appearance_blends(
    appearances: tuple[ObjectRevision, ...], blends: tuple[ObjectRevision, ...]
) -> tuple[ObjectRevision, ...]:
    """Combine shading and blend edits to the same appearance resources."""
    shading_by_ref = {revision.ref: revision for revision in appearances}
    combined = []
    for revision in blends:
        shading = shading_by_ref.pop(revision.ref, None)
        if shading is None:
            combined.append(revision)
            continue
        blend_resources = _raw_entries_at(revision.entries[0][1], 0)
        shading_resources = _raw_entries_at(shading.entries[0][1], 0)
        category = _entry(shading_resources, "/Shading")
        if category is None:
            raise ValueError("appearance shading revision has no shading category")
        value = _raw_dict(blend_resources, {"/Shading": category})
        combined.append(ObjectRevision(revision.ref, (("/Resources", value),)))
    combined.extend(shading_by_ref.values())
    return tuple(combined)


def _group_inline_edits(edits: tuple[InlineEdit, ...]) -> dict[int, tuple[InlineEdit, ...]]:
    """Group inline image edits by their page."""
    grouped: dict[int, list[InlineEdit]] = defaultdict(list)
    for edit in edits:
        grouped[edit.page_index].append(edit)
    return {index: tuple(page_edits) for index, page_edits in grouped.items()}


def _deduplicate_transfer_blockers(blockers: list[PlanBlocker]) -> tuple[PlanBlocker, ...]:
    reported: set[int | None] = set()
    result: list[PlanBlocker] = []
    for blocker in blockers:
        if blocker.message == TRANSFER_FUNCTION_MESSAGE:
            if blocker.page_index in reported:
                continue
            reported.add(blocker.page_index)
        result.append(blocker)
    return tuple(result)


def _xfa_revisions(
    revision: ObjectRevision | None,
    decoder: IndependentContentDecoder,
    operation: ColorOperation,
    blockers: list[PlanBlocker],
    *,
    all_pages: bool,
) -> tuple[ObjectRevision, ...]:
    """Qualify the document-wide XFA handling of a changed plan."""
    if isinstance(operation, Background):
        if has_static_xfa(decoder.reader):
            blockers.append(
                PlanBlocker(
                    RejectionCode.UNSUPPORTED_ANNOTATION_COLOR,
                    None,
                    None,
                    None,
                    "background changes are unsupported for documents with static XFA",
                )
            )
        return ()
    if revision is None:
        return ()
    if all_pages:
        return (revision,)
    blockers.append(
        PlanBlocker(
            RejectionCode.UNSAFE_RESOURCE_ISOLATION,
            None,
            revision.ref,
            None,
            "XFA removal requires all pages",
        )
    )
    return ()


def _plan_strict_bytes(
    source: bytes,
    operation: ColorOperation,
    policy: TransformPolicy,
    prepared: _PreparedSource,
    input_blockers: list[PlanBlocker],
) -> TransformPlan:
    """Plan a color transformation of an immutable PDF snapshot."""
    inventory = prepared.inventory
    selected_pages, selected = _selected_pages(inventory, policy)
    tally = _Tally()
    blockers = input_blockers.copy()
    qpdf_version, lcms_version = "", 0
    revisions: tuple[ContentRevision, ...] = ()
    object_revisions: tuple[ObjectRevision, ...] = ()
    images_recolored = 0
    inline_recolored = 0
    image_result = ImageEdits((), (), 0, ())
    isolation = ResourceIsolation()
    canvases: tuple[PageCanvas, ...] = ()
    affected: tuple[int, ...] = ()
    pages = _Pages(inventory, operation, policy, tally, ColorResolver(None, policy.inspection))
    if not blockers:
        native = prepared.interpretation(source, policy)
        chosen = _selected_native_pages(native.pages, selected)
        qpdf_version, lcms_version = native.qpdf_version, native.lcms_version
        shading_result, shading_failures = plan_shadings(
            source, inventory, operation, policy, chosen
        )
        direct_edits, appearance_revisions, appearance_blockers = _appearance_shadings(
            source, inventory, policy, native, shading_result.direct
        )
        for page_index, span_index, failure in shading_failures:
            span = native.pages[page_index].spans[span_index]
            blockers.append(
                PlanBlocker(
                    failure.code,
                    page_index,
                    _ref(span),
                    span.offset,
                    str(failure),
                    _invocation_path(native.pages[page_index], span_index),
                )
            )
        # One independent reader serves every planning stage; the verifier opens its own.
        decoder = prepared.content_decoder(source, policy)
        pages.colors = _color_resolver(decoder, policy, chosen, operation)
        image_result = plan_images(decoder, inventory, chosen, operation, policy)
        inline_result = plan_inline_images(decoder, inventory, chosen, operation, policy)
        pages.inline_edits = _group_inline_edits(inline_result.edits)
        annotation_result = plan_annotations(source, inventory, operation, policy)
        blend_result = plan_blends(source, inventory, operation, policy, chosen)
        resource_revisions = _merge_appearance_blends(appearance_revisions, blend_result.revisions)
        blockers.extend(
            _located_blocker(
                native.pages, item.code, item.page_index, item.span_index, item.message
            )
            for item in blend_result.failures
        )
        images_recolored, inline_recolored = image_result.recolored, len(inline_result.edits)
        blockers.extend(
            (
                *appearance_blockers,
                *_object_blockers(image_result, inline_result, annotation_result),
            )
        )
        _plan_selected_pages(pages, native.pages, selected, direct_edits)
        blockers.extend(
            _selection_blockers(
                inventory,
                native.pages,
                selected,
                (
                    *shading_result.revisions,
                    *resource_revisions,
                    *image_result.revisions,
                    *annotation_result.revisions,
                ),
                shading_result.revisions,
            )
        )
        blockers.extend(pages.blockers)
        if not blockers:
            routing = route_streams(pages.routed, inventory)
            blockers.extend(
                PlanBlocker(code, None, ref, None, message)
                for code, ref, message in routing.blockers
            )
            revisions, isolation = routing.revisions, routing.isolation
            object_revisions = (
                *shading_result.revisions,
                *resource_revisions,
                *image_result.revisions,
                *annotation_result.revisions,
            )
            canvases = _allocate_canvases(inventory, isolation, pages.canvases)
            # XFA-aware viewers would show the original form over a recolored document.
            if revisions or object_revisions or canvases or not isolation.empty:
                object_revisions += _xfa_revisions(
                    annotation_result.form,
                    decoder,
                    operation,
                    blockers,
                    all_pages=len(selected) == inventory.page_count,
                )
            affected = tuple(
                sorted(
                    {
                        *routing.affected_pages,
                        *shading_result.affected_pages,
                        *image_result.affected_pages,
                        *annotation_result.affected_pages,
                        *blend_result.affected_pages,
                        *(index for index, _ in pages.canvases),
                    }
                )
            )
    if blockers:
        revisions, object_revisions, isolation, canvases, affected = (
            (),
            (),
            ResourceIsolation(),
            (),
            (),
        )
        logger.info("transformation plan rejected with %d blockers", len(blockers))
    return TransformPlan(
        schema_version=PLAN_SCHEMA_VERSION,
        input_sha256=inventory.input_sha256,
        operation=operation,
        selector=policy.selector,
        images=policy.images,
        allow_partial=policy.allow_partial,
        selected_pages=selected_pages,
        requested_pages=selected_pages,
        skipped_pages=(),
        skipped_blockers=(),
        assumptions=(
            *(_ASSUMPTIONS[family] for family in sorted(tally.families)),
            *(
                _SPACE_ASSUMPTIONS[kind].format(version=lcms_version)
                for kind in _space_kinds(tally)
            ),
        ),
        qpdf_version=qpdf_version,
        lcms_version=lcms_version,
        profiles=_profiles(tally.specs | image_result.profile_specs),
        cmyk_profile=policy.cmyk_profile,
        cmyk_conversion=policy.cmyk_conversion,
        approximate=CMYK_FORMULA in tally.specs or CMYK_FORMULA in image_result.profile_specs,
        revisions=revisions,
        object_revisions=object_revisions,
        isolation=isolation,
        canvases=canvases,
        backgrounds=tuple(pages.backgrounds),
        affected_pages=affected,
        counts=PlanCounts(
            paints=tally.paints,
            paints_selected=tally.paints_selected,
            paints_changed=tally.paints_changed,
            operands_changed=tally.operands_changed,
            instructions_replaced=tally.instructions_replaced,
            insertions=tally.insertions,
            images_skipped=tally.images_skipped,
            images_recolored=(images_recolored + inline_recolored) if not blockers else 0,
            text_paints_in_forms=tally.text_paints_in_forms,
            clones=len(isolation.clones),
            resource_copies=len(isolation.copies),
            canvases=len(canvases),
            backgrounds_recolored=pages.backgrounds_recolored if not blockers else 0,
            opaque_image_pages=(
                sum(item.opaque_image for item in pages.backgrounds)
                if policy.images == "skip"
                else 0
            ),
        ),
        blockers=_deduplicate_transfer_blockers(blockers),
    )


def plan_bytes(
    source: bytes, operation: ColorOperation, policy: TransformPolicy | None = None
) -> TransformPlan:
    """Plan strict or page-atomic partial edits for an immutable PDF snapshot."""
    selected = policy or TransformPolicy()
    prepared = _PreparedSource(inspect_bytes(source, selected.inspection))
    return _plan_prepared(source, operation, selected, prepared)


def _plan_prepared(
    source: bytes,
    operation: ColorOperation,
    selected: TransformPolicy,
    prepared: _PreparedSource,
) -> TransformPlan:
    strict_policy = replace(selected, allow_partial=False)
    input_blockers = _input_blockers(source, prepared.inventory, selected)
    plan = _plan_strict_bytes(source, operation, strict_policy, prepared, input_blockers)
    if not selected.allow_partial:
        return plan
    if not plan.rejected:
        return replace(plan, allow_partial=True)
    requested = plan.requested_pages
    skipped: set[int] = set()
    diagnostics: list[PlanBlocker] = []
    while plan.rejected:
        if any(blocker.page_index is None for blocker in plan.blockers):
            return replace(
                plan,
                allow_partial=True,
                requested_pages=requested,
                skipped_pages=tuple(sorted(skipped)),
                skipped_blockers=tuple(diagnostics),
            )
        diagnostics.extend(plan.blockers)
        previous = len(skipped)
        skipped.update(
            blocker.page_index for blocker in plan.blockers if blocker.page_index is not None
        )
        if len(skipped) == previous:
            return replace(
                plan,
                allow_partial=True,
                requested_pages=requested,
                skipped_pages=tuple(sorted(skipped)),
                skipped_blockers=tuple(diagnostics),
            )
        remaining = tuple(page for page in requested if page not in skipped)
        if not remaining:
            return replace(
                plan,
                allow_partial=True,
                selected_pages=(),
                requested_pages=requested,
                skipped_pages=tuple(sorted(skipped)),
                skipped_blockers=tuple(diagnostics),
                assumptions=(),
                approximate=False,
                profiles=(),
                revisions=(),
                object_revisions=(),
                isolation=ResourceIsolation(),
                canvases=(),
                backgrounds=(),
                affected_pages=(),
                counts=PlanCounts(),
                blockers=(),
            )
        plan = _plan_strict_bytes(
            source, operation, replace(strict_policy, pages=remaining), prepared, input_blockers
        )
    return replace(
        plan,
        allow_partial=True,
        requested_pages=requested,
        skipped_pages=tuple(sorted(skipped)),
        skipped_blockers=tuple(diagnostics),
    )
