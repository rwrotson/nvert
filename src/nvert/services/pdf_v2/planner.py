import hashlib
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from nvert.services.pdf_v2.background import (
    PageBackground,
    canvas_failure,
    canvas_program,
    classify,
)
from nvert.services.pdf_v2.colors import RGB8, ColorFamily, ColorValue, format_number, parse_number
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode
from nvert.services.pdf_v2.inspect import inspect_bytes
from nvert.services.pdf_v2.native import (
    NativeColorOp,
    NativePage,
    NativePaint,
    NativeSpan,
    interpret_document,
)
from nvert.services.pdf_v2.operations import (
    Background,
    ColorOperation,
    Invert,
    PaintOperation,
    PaintSelector,
    SetColor,
    TransformPolicy,
)
from nvert.services.pdf_v2.routing import PatchKey, RoutedPage, route_streams
from nvert.services.pdf_v2.types import (
    ContentRevision,
    DocumentInventory,
    ObjectRef,
    PageCanvas,
    PageGeometry,
    ResourceIsolation,
)

logger = logging.getLogger(__name__)

PLAN_SCHEMA_VERSION = 3
_INITIAL = -1
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_INHERITED = -2
_RESET_OPERATORS = frozenset({"cs", "CS"})
_DEVICE_SPACE_NAMES = frozenset({b"/DeviceGray", b"/DeviceRGB"})
_COMPONENT_OPERATORS = frozenset({"sc", "SC", "scn", "SCN"})
_FAMILIES: dict[str, ColorFamily] = {"DeviceGray": "DeviceGray", "DeviceRGB": "DeviceRGB"}
_WHITE: RGB8 = (255, 255, 255)
_BLACK: RGB8 = (0, 0, 0)
_ASSUMPTIONS: dict[ColorFamily, str] = {
    "DeviceGray": "DeviceGray is interpreted as neutral screen gray",
    "DeviceRGB": "DeviceRGB is interpreted as encoded sRGB",
}

type Channel = Literal["fill", "stroke"]
type _UseKey = tuple[Channel, int]


@dataclass(frozen=True, slots=True)
class PlanBlocker:
    """Identify a feature that prevents the requested transformation."""

    code: RejectionCode
    page_index: int | None
    stream: ObjectRef | None
    offset: int | None
    message: str


@dataclass(frozen=True, slots=True)
class PlanCounts:
    """Count the paint uses a plan inspected, selected, and changed."""

    paints: int = 0
    paints_selected: int = 0
    paints_changed: int = 0
    operands_changed: int = 0
    instructions_replaced: int = 0
    insertions: int = 0
    images_skipped: int = 0
    text_paints_in_forms: int = 0
    clones: int = 0
    resource_copies: int = 0
    canvases: int = 0
    backgrounds_recolored: int = 0
    # Pages where an opaque image, preserved by policy, hides any canvas beneath it.
    opaque_image_pages: int = 0


@dataclass(frozen=True, slots=True)
class TransformPlan:
    """An immutable, verifiable set of content edits for one input snapshot."""

    schema_version: int
    input_sha256: str
    operation: ColorOperation
    selector: PaintSelector
    assumptions: tuple[str, ...]
    qpdf_version: str
    lcms_version: int
    revisions: tuple[ContentRevision, ...]
    # Clones and copy-on-write resources that route selected invocations to edited copies.
    isolation: ResourceIsolation
    # New first content streams that paint authorized background fills, in page order.
    canvases: tuple[PageCanvas, ...]
    backgrounds: tuple[PageBackground, ...]
    affected_pages: tuple[int, ...]
    counts: PlanCounts
    blockers: tuple[PlanBlocker, ...]

    @property
    def rejected(self) -> bool:
        """Report whether a blocker prevents applying the plan."""
        return bool(self.blockers)

    @property
    def unchanged(self) -> bool:
        """Report whether an accepted plan leaves the document byte-identical."""
        return (
            not self.blockers and not self.revisions and self.isolation.empty and not self.canvases
        )


@dataclass(frozen=True, slots=True)
class _Edit:
    occurrence: int
    stream: ObjectRef
    offset: int
    length: int
    source_sha256: str
    replacement: bytes
    sequence: int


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


def _ref(span: NativeSpan) -> ObjectRef:
    return ObjectRef(span.object_number, span.generation)


def _occurrences(page: NativePage) -> list[int]:
    """Number each executed stream: every page Contents stream, then every invocation."""
    result = []
    occurrence = -1
    for invocation in page.invocations:
        previous: tuple[ObjectRef, int] | None = None
        for span in page.spans[invocation.first_span : invocation.end_span]:
            ref = _ref(span)
            if previous is None or ref != previous[0] or (span.offset == 0 and previous[1] != 0):
                occurrence += 1
            result.append(occurrence)
            previous = (ref, span.offset + span.length)
    return result


def _instruction_text(spans: tuple[NativeSpan, ...], op: NativeColorOp) -> bytes:
    return b" ".join(
        [*(spans[index].raw for index in op.operand_spans), spans[op.operator_span].raw]
    )


def _setter(channel: Channel, value: ColorValue) -> bytes:
    operator = b"g" if value.family == "DeviceGray" else b"rg"
    if channel == "stroke":
        operator = operator.upper()
    return value.operands() + b" " + operator


def _wrap(instruction: bytes) -> bytes:
    # Surrounding newlines keep inserted tokens separate from their neighbors.
    return b"\n" + instruction + b"\n"


class _PagePlanner:
    """Plan the edits of one interpreted page."""

    def __init__(
        self,
        page: NativePage,
        operation: PaintOperation,
        selector: PaintSelector,
        tally: _Tally,
        only: frozenset[int] | None = None,
    ) -> None:
        self._page = page
        self._operation = operation
        self._selector = selector
        self._only = only
        self._tally = tally
        self._occurrence = _occurrences(page)
        self.edits: list[_Edit] = []
        self.blockers: list[PlanBlocker] = []
        self._values = [self._value(op) for op in page.color_ops]

    def _block(self, code: RejectionCode, span: int | None, message: str) -> None:
        location = self._page.spans[span] if span is not None and span >= 0 else None
        self.blockers.append(
            PlanBlocker(
                code,
                self._page.page_index,
                _ref(location) if location is not None else None,
                location.offset if location is not None else None,
                message,
            )
        )

    def _value(self, op: NativeColorOp) -> ColorValue | None:
        family = _FAMILIES.get(op.family)
        if family is None:
            return None
        if op.op in _RESET_OPERATORS:
            return ColorValue.black(family)
        try:
            components = tuple(parse_number(self._page.spans[i].raw) for i in op.operand_spans)
            return ColorValue(family, components)
        except ValueError:
            self._block(RejectionCode.INVALID_CONTENT, op.operator_span, "invalid color operand")
            return None

    def _source_value(self, source: int) -> ColorValue | None:
        if source == _INITIAL:
            return ColorValue.black("DeviceGray")
        return self._values[source]

    def _add(self, span: int, *, after: bool, length: int, replacement: bytes) -> None:
        target = self._page.spans[span]
        offset = target.offset + target.length if after else target.offset
        raw = b"" if length == 0 else self._raw_range(span, length)
        self.edits.append(
            _Edit(
                self._occurrence[span],
                _ref(target),
                offset,
                len(raw),
                hashlib.sha256(raw).hexdigest(),
                replacement,
                len(self.edits),
            )
        )

    def _raw_range(self, first: int, count: int) -> bytes:
        return b"".join(span.raw for span in self._page.spans[first : first + count])

    def _insert(self, span: int, instruction: bytes, *, after: bool) -> None:
        self._tally.insertions += 1
        self._add(span, after=after, length=0, replacement=_wrap(instruction))

    def _space_dependents(self, channel: Channel, source: int) -> bool:
        return any(
            op.target == channel and op.space_source == source and op.op in _COMPONENT_OPERATORS
            for op in self._page.color_ops
        )

    def _same_stream(self, first: int, last: int) -> bool:
        return len({self._occurrence[i] for i in range(first, last + 1)}) == 1

    def _edit_source(
        self, channel: Channel, source: int, value: ColorValue, target: ColorValue
    ) -> None:
        family_changes = target.family != value.family
        if source == _INITIAL:
            if family_changes and self._space_dependents(channel, _INITIAL):
                self._block(
                    RejectionCode.UNSUPPORTED_COLOR_CHANGE, None, "initial color space is reused"
                )
                return
            self._insert(0, _setter(channel, target), after=False)
            return
        op = self._page.color_ops[source]
        if family_changes and self._space_dependents(channel, source):
            self._block(
                RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                op.operator_span,
                "replacement changes a color space that later components use",
            )
            return
        if op.op in _RESET_OPERATORS:
            setter = (
                _setter(channel, target)
                if family_changes
                else target.operands() + (b" SC" if channel == "stroke" else b" sc")
            )
            self._insert(op.operator_span, setter, after=True)
            return
        if not family_changes:
            self._replace_operands(op, target)
            return
        if op.op in _COMPONENT_OPERATORS or not self._same_stream(op.first_span, op.operator_span):
            self._block(
                RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                op.operator_span,
                "replacement needs a color space change this instruction cannot express",
            )
            return
        self._tally.instructions_replaced += 1
        self._add(
            op.first_span,
            after=False,
            length=op.operator_span - op.first_span + 1,
            replacement=_setter(channel, target),
        )

    def _replace_operands(self, op: NativeColorOp, target: ColorValue) -> None:
        for span, component in zip(op.operand_spans, target.components, strict=True):
            if parse_number(self._page.spans[span].raw) == component:
                continue
            self._tally.operands_changed += 1
            self._add(span, after=False, length=1, replacement=format_number(component))

    def _restore(self, channel: Channel, source: int) -> bytes:
        if source == _INITIAL:
            return _setter(channel, ColorValue.black("DeviceGray"))
        op = self._page.color_ops[source]
        text = _instruction_text(self._page.spans, op)
        if op.op not in _COMPONENT_OPERATORS:
            return text
        if op.space_source == _INITIAL:
            space = _setter(channel, ColorValue.black("DeviceGray"))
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

    def _collect(
        self,
    ) -> tuple[dict[_UseKey, list[tuple[int, bool]]], dict[_UseKey, tuple[ColorValue, ColorValue]]]:
        """Group paint uses by their defining color and find the colors that change."""
        groups: dict[_UseKey, list[tuple[int, bool]]] = defaultdict(list)
        changes: dict[_UseKey, tuple[ColorValue, ColorValue]] = {}
        changed_paints: set[int] = set()
        for index, paint in enumerate(self._page.paints):
            self._tally.paints += 1
            selected = self._selector.selects(self._role(paint)) and (
                self._only is None or index in self._only
            )
            self._tally.paints_selected += selected
            for key in self._channels(paint):
                groups[key].append((index, selected))
                value = self._source_value(key[1])
                if not selected or value is None:
                    continue
                self._tally.families.add(value.family)
                target = self._operation.apply(value)
                if target != value:
                    changes[key] = (value, target)
                    changed_paints.add(index)
        self._tally.paints_changed += len(changed_paints)
        return groups, changes

    def plan(self) -> None:
        """Plan source edits first, then local set and restore pairs in content order."""
        groups, changes = self._collect()
        local: dict[int, list[tuple[Channel, int, ColorValue]]] = defaultdict(list)
        for (channel, source), (value, target) in changes.items():
            uses = groups[(channel, source)]
            if all(selected for _, selected in uses):
                self._edit_source(channel, source, value, target)
                continue
            for index, selected in uses:
                if selected:
                    local[index].append((channel, source, target))
        for index in sorted(local):
            self._local_edit(self._page.paints[index], local[index])

    def _named_restore(self, source: int) -> bool:
        """Report whether restoring a color op names a color-space resource."""
        if source == _INITIAL:
            return False
        op = self._page.color_ops[source]
        if op.op in _COMPONENT_OPERATORS and op.space_source != _INITIAL:
            op = self._page.color_ops[op.space_source]
        return op.op in _RESET_OPERATORS and op.resource not in _DEVICE_SPACE_NAMES

    def _local_edit(
        self, paint: NativePaint, changes: list[tuple[Channel, int, ColorValue]]
    ) -> None:
        for _, source, _ in changes:
            # A resource name can mean another color space in the paint's own resources.
            if self._named_restore(source) and (
                self._page.color_ops[source].invocation != paint.invocation
            ):
                self._block(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    paint.operator_span,
                    "restoring the color would name a resource of another invocation",
                )
                return
        setters = b" ".join(_setter(channel, target) for channel, _, target in changes)
        restores = b" ".join(self._restore(channel, source) for channel, source, _ in changes)
        self._insert(paint.start_span, setters, after=False)
        self._insert(paint.operator_span, restores, after=True)


_TEXT_KINDS = frozenset({"text", "type3_text"})


def _text_paints_in_forms(page: NativePage) -> int:
    return sum(
        paint.kind in _TEXT_KINDS and page.invocations[paint.invocation].kind == "form"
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
            )
        )
    return blockers


def _appearance_blockers(
    source: bytes, inventory: DocumentInventory, policy: TransformPolicy
) -> list[PlanBlocker]:
    appearances = [
        (page_index, use.stream)
        for page_index, page in enumerate(inventory.page_annotations)
        for annotation in page.annotations
        for use in annotation.appearances
    ]
    if not appearances:
        return []
    decoder = IndependentContentDecoder(source, inventory, policy=policy.inspection)
    return [
        PlanBlocker(
            RejectionCode.UNSUPPORTED_ANNOTATION_APPEARANCE,
            page_index,
            stream,
            None,
            "annotation appearance paints content",
        )
        for page_index, stream in appearances
        if decoder.decode_stream(stream).strip()
    ]


def _input_blockers(inventory: DocumentInventory, policy: TransformPolicy) -> list[PlanBlocker]:
    blockers = []
    if inventory.signed:
        blockers.append(
            PlanBlocker(
                RejectionCode.SIGNED_INPUT, None, None, None, "signed input is inspect-only"
            )
        )
    if inventory.encrypted and policy.inspection.password:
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


def _routed_page(page: NativePage, edits: list[_Edit]) -> RoutedPage:
    occurrences = _occurrences(page)
    decoded: dict[int, tuple[ObjectRef, bytearray]] = {}
    for span, occurrence in zip(page.spans, occurrences, strict=True):
        decoded.setdefault(occurrence, (_ref(span), bytearray()))[1].extend(span.raw)
    by_occurrence: dict[int, list[_Edit]] = defaultdict(list)
    for edit in edits:
        by_occurrence[edit.occurrence].append(edit)
    return RoutedPage(
        page,
        tuple(occurrences),
        {occurrence: (ref, bytes(data)) for occurrence, (ref, data) in decoded.items()},
        {occurrence: frozenset(_merge(items)) for occurrence, items in by_occurrence.items()},
    )


def _read_source(source: Path, policy: TransformPolicy) -> bytes:
    limit = policy.inspection.max_input_bytes
    try:
        with source.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError as error:
        raise InspectionError(RejectionCode.INPUT_IO, "cannot read input") from error
    if len(data) > limit:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")
    return data


def plan_transform(
    source: Path, operation: ColorOperation, policy: TransformPolicy | None = None
) -> TransformPlan:
    """Plan a color transformation of a PDF file without writing output."""
    selected = policy or TransformPolicy()
    return plan_bytes(_read_source(source, selected), operation, selected)


@dataclass(slots=True)
class _Pages:
    """Plan pages in order and collect what routing and canvas allocation consume."""

    inventory: DocumentInventory
    operation: ColorOperation
    policy: TransformPolicy
    tally: _Tally
    routed: list[RoutedPage] = field(default_factory=list)
    blockers: list[PlanBlocker] = field(default_factory=list)
    backgrounds: list[PageBackground] = field(default_factory=list)
    # Page indexes and canvas programs, in page order.
    canvases: list[tuple[int, bytes]] = field(default_factory=list)
    backgrounds_recolored: int = 0

    def add(self, page: NativePage) -> None:
        """Plan one page's paint edits and background."""
        tally = self.tally
        tally.images_skipped += page.images_skipped
        tally.text_paints_in_forms += _text_paints_in_forms(page)
        geometry = self.inventory.page_geometry[page.page_index]
        background = classify(page, geometry)
        self.backgrounds.append(background)
        page_blockers = _page_blockers(page)
        planner, canvas = _page_planner(
            page, background, self.operation, self.policy.selector, tally
        )
        changed = tally.paints_changed
        if not page_blockers:
            planner.plan()
        recolors = isinstance(self.operation, Background) and tally.paints_changed > changed
        self.backgrounds_recolored += recolors
        self.blockers.extend(page_blockers)
        self.blockers.extend(planner.blockers)
        if isinstance(self.operation, Background) and background.kind == "ambiguous":
            self.blockers.append(_background_blocker(page, background, background.reason))
        elif canvas is not None:
            self._add_canvas(page, background, geometry, canvas)
        self.routed.append(_routed_page(page, planner.edits))

    def _add_canvas(
        self,
        page: NativePage,
        background: PageBackground,
        geometry: PageGeometry | None,
        color: RGB8,
    ) -> None:
        failure = canvas_failure(geometry, color)
        if failure is not None or geometry is None:
            self.blockers.append(_background_blocker(page, background, failure or ""))
            return
        tagged = self.inventory.catalog_features.structure_tree
        self.canvases.append((page.page_index, canvas_program(geometry, color, tagged=tagged)))


def _background_blocker(page: NativePage, background: PageBackground, message: str) -> PlanBlocker:
    span = page.spans[background.span] if background.span is not None else None
    return PlanBlocker(
        RejectionCode.AMBIGUOUS_BACKGROUND,
        page.page_index,
        _ref(span) if span is not None else None,
        span.offset if span is not None else None,
        message,
    )


def _page_planner(
    page: NativePage,
    background: PageBackground,
    operation: ColorOperation,
    selector: PaintSelector,
    tally: _Tally,
) -> tuple[_PagePlanner, RGB8 | None]:
    """Return the page's paint planner and the canvas color it needs, if any."""
    if isinstance(operation, Background):
        target = SetColor(operation.color)
        if background.kind == "explicit" and background.paint is not None:
            only = frozenset({background.paint})
            return _PagePlanner(page, target, PaintSelector(), tally, only), None
        return _PagePlanner(page, target, PaintSelector(), tally, frozenset()), operation.color
    canvas = (
        isinstance(operation, Invert)
        and operation.canvas == "invert"
        and background.kind != "explicit"
    )
    return _PagePlanner(page, operation, selector, tally), _BLACK if canvas else None


def _allocate_canvases(
    inventory: DocumentInventory, isolation: ResourceIsolation, programs: list[tuple[int, bytes]]
) -> tuple[PageCanvas, ...]:
    """Number canvas streams after the isolation objects, in page order."""
    first = inventory.next_object_number + len(isolation.new_refs)
    return tuple(
        PageCanvas(inventory.page_refs[page_index], ObjectRef(first + offset, 0), content)
        for offset, (page_index, content) in enumerate(programs)
    )


def plan_bytes(
    source: bytes, operation: ColorOperation, policy: TransformPolicy | None = None
) -> TransformPlan:
    """Plan a color transformation of an immutable PDF snapshot."""
    policy = policy or TransformPolicy()
    inventory = inspect_bytes(source, policy.inspection)
    tally = _Tally()
    blockers = _input_blockers(inventory, policy)
    qpdf_version, lcms_version = "", 0
    revisions: tuple[ContentRevision, ...] = ()
    isolation = ResourceIsolation()
    canvases: tuple[PageCanvas, ...] = ()
    affected: tuple[int, ...] = ()
    pages = _Pages(inventory, operation, policy, tally)
    if not blockers:
        native = interpret_document(source, inventory, policy)
        qpdf_version, lcms_version = native.qpdf_version, native.lcms_version
        blockers.extend(_appearance_blockers(source, inventory, policy))
        for page in native.pages:
            pages.add(page)
        blockers.extend(pages.blockers)
        if not blockers:
            routing = route_streams(pages.routed, inventory)
            blockers.extend(
                PlanBlocker(code, None, ref, None, message)
                for code, ref, message in routing.blockers
            )
            revisions, isolation = routing.revisions, routing.isolation
            canvases = _allocate_canvases(inventory, isolation, pages.canvases)
            affected = tuple(
                sorted({*routing.affected_pages, *(index for index, _ in pages.canvases)})
            )
    if blockers:
        revisions, isolation, canvases, affected = (), ResourceIsolation(), (), ()
        logger.info("transformation plan rejected with %d blockers", len(blockers))
    return TransformPlan(
        schema_version=PLAN_SCHEMA_VERSION,
        input_sha256=inventory.input_sha256,
        operation=operation,
        selector=policy.selector,
        assumptions=tuple(_ASSUMPTIONS[family] for family in sorted(tally.families)),
        qpdf_version=qpdf_version,
        lcms_version=lcms_version,
        revisions=revisions,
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
            text_paints_in_forms=tally.text_paints_in_forms,
            clones=len(isolation.clones),
            resource_copies=len(isolation.copies),
            canvases=len(canvases),
            backgrounds_recolored=pages.backgrounds_recolored if not blockers else 0,
            opaque_image_pages=sum(item.opaque_image for item in pages.backgrounds),
        ),
        blockers=tuple(blockers),
    )
