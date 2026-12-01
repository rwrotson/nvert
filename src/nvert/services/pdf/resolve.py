import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final, final

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    PdfObject,
    StreamObject,
)

from nvert.services.pdf.colors import ColorValue, parse_number
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get, unresolved_get
from nvert.services.pdf.errors import PARSER_ERRORS, InspectionError, RejectionCode
from nvert.services.pdf.native import NativeColorOp, NativePage
from nvert.services.pdf.operations import CmykConversion, PaintOperation
from nvert.services.pdf.profiles import SCREEN_TOLERANCE, ProfileRejection, ScreenTable
from nvert.services.pdf.spaces import (
    CMYK_FORMULA,
    BaseColor,
    CieSpace,
    CieSpec,
    ColorantSpace,
    Components,
    DeviceFamily,
    DeviceSpace,
    IndexedSpace,
    PatternSpace,
    Space,
    SpaceError,
    build_space,
    cie_specs,
    default_space,
    family_name,
    initial_components,
    lookup_entry,
    overprint_sensitive,
    resolve_color,
)
from nvert.services.pdf.types import InspectionPolicy, ObjectRef

_INITIAL: Final[int] = -1
_PLACES: Final[Decimal] = Decimal("0.000001")
_RESET_OPERATORS: Final[frozenset[str]] = frozenset({"cs", "CS"})
_DEVICE_OPERATORS: Final[Mapping[str, DeviceFamily]] = {
    "k": "DeviceCMYK",
    "K": "DeviceCMYK",
    "g": "DeviceGray",
    "G": "DeviceGray",
    "rg": "DeviceRGB",
    "RG": "DeviceRGB",
}
_DEVICE_NAMES: Final[Mapping[bytes, DeviceFamily]] = {
    b"/DeviceGray": "DeviceGray",
    b"/DeviceRGB": "DeviceRGB",
    b"/DeviceCMYK": "DeviceCMYK",
}

type Resources = DictionaryObject | None


def _dictionary(value: object) -> DictionaryObject | None:
    resolved = value.get_object() if isinstance(value, PdfObject) else None
    return resolved if isinstance(resolved, DictionaryObject) else None


def _own_resources(owner: DictionaryObject | None, inherited: Resources) -> Resources:
    resources = _dictionary(resolved_get(owner, "/Resources")) if owner is not None else None
    return inherited if resources is None else resources


def lookup_name(dictionary: DictionaryObject | None, name: bytes) -> PdfObject | None:
    """Return the entry of a name that the native interpreter decoded to bytes."""
    if dictionary is None:
        return None
    for key, value in dictionary.items():
        if name in (key.encode("utf-8", "surrogateescape"), key.encode("latin-1", "replace")):
            return value if isinstance(value, PdfObject) else None
    return None


class SpaceBuilder:
    """Build color spaces from one independent reader, caching streams and spaces."""

    def __init__(
        self,
        decoder: IndependentContentDecoder,
        cmyk_profile: bytes | None = None,
        cmyk_conversion: CmykConversion = "profile",
    ) -> None:
        self._decoder = decoder
        self._streams: dict[ObjectRef, bytes] = {}
        # Spaces by the identity of their PDF object, which the reader keeps alive.
        self._spaces: dict[int, Space | SpaceError] = {}
        self._defaults: dict[tuple[int, DeviceFamily], DeviceSpace | SpaceError] = {}
        self._supplied = cmyk_profile
        self._conversion = cmyk_conversion
        self._extra: dict[CieSpec, bytes] = {}
        self._cmyk: CieSpec | None = None
        self._cmyk_resolved = False

    @property
    def cmyk(self) -> CieSpec | None:
        """Return the document's CMYK space: the output intent's, the supplied, or the formula."""
        if not self._cmyk_resolved:
            self._cmyk_resolved = True
            self._cmyk = self._output_intent()
            if self._cmyk is None and self._supplied is not None:
                self._cmyk = CieSpec("icc", 4, (), None, hashlib.sha256(self._supplied).hexdigest())
                self._extra[self._cmyk] = self._supplied
            if self._cmyk is None and self._conversion == "formula":
                self._cmyk = CMYK_FORMULA
        return self._cmyk

    def _output_intent(self) -> CieSpec | None:
        """Return the one CMYK destination profile of the output intents, if there is one."""
        try:
            root = _dictionary(resolved_get(self._decoder.reader.trailer, "/Root"))
            intents = resolved_get(root, "/OutputIntents") if root is not None else None
        except PARSER_ERRORS:
            return None
        specs = set()
        for intent in intents if isinstance(intents, ArrayObject) else []:
            entry = _dictionary(intent)
            profile = unresolved_get(entry, "/DestOutputProfile") if entry is not None else None
            if not isinstance(profile, IndirectObject):
                continue
            stream = profile.get_object()
            if isinstance(stream, StreamObject) and resolved_get(stream, "/N") == 4:  # noqa: PLR2004 - CMYK
                ref = ObjectRef(profile.idnum, profile.generation)
                specs.add(CieSpec("icc", 4, (), ref, hashlib.sha256(self.decode(ref)).hexdigest()))
        return specs.pop() if len(specs) == 1 else None

    @property
    def reader(self) -> PdfReader:
        """Return the independent reader the spaces are built from."""
        return self._decoder.reader

    def decode(self, ref: ObjectRef) -> bytes:
        """Decode and cache one indirect stream."""
        if ref not in self._streams:
            self._streams[ref] = self._decoder.decode_stream(ref)
        return self._streams[ref]

    def space(self, value: PdfObject) -> Space:
        """Build the space of a name or array, or raise its SpaceError."""
        key = id(value.get_object())
        if key not in self._spaces:
            try:
                self._spaces[key] = build_space(value, self.decode, self.cmyk)
            except SpaceError as error:
                self._spaces[key] = error
            except PARSER_ERRORS as error:
                self._spaces[key] = SpaceError(RejectionCode.MALFORMED_INPUT, str(error))
        built = self._spaces[key]
        if isinstance(built, SpaceError):
            raise built
        return built

    def device(self, resources: Resources, family: DeviceFamily) -> DeviceSpace:
        """Return a device space with the default space of the resources, if any."""
        key = (id(resources), family)
        if key not in self._defaults:
            try:
                self._defaults[key] = default_space(resources, family, self.decode, self.cmyk)
            except SpaceError as error:
                self._defaults[key] = error
        built = self._defaults[key]
        if isinstance(built, SpaceError):
            raise built
        return built

    def named(self, resources: Resources, name: bytes) -> Space:
        """Resolve the operand of cs or CS in the given resources."""
        if name in _DEVICE_NAMES:
            return self.device(resources, _DEVICE_NAMES[name])
        if name == b"/Pattern":
            return PatternSpace()
        spaces = (
            _dictionary(resolved_get(resources, "/ColorSpace")) if resources is not None else None
        )
        value = lookup_name(spaces, name)
        if value is None:
            raise SpaceError(RejectionCode.MISSING_RESOURCE, "missing color space resource")
        resolved = value.get_object()
        if isinstance(resolved, NameObject) and resolved.encode("latin-1") in _DEVICE_NAMES:
            return self.device(resources, _DEVICE_NAMES[resolved.encode("latin-1")])
        return self.space(value)

    def data(self, specs: Iterable[CieSpec]) -> dict[CieSpec, bytes]:
        """Return the decoded profile data of the ICC specs."""
        return {
            spec: self._streams[spec.stream] if spec.stream is not None else self._extra[spec]
            for spec in specs
            if spec.kind == "icc"
        }


def load_colors(
    table: ScreenTable, builder: SpaceBuilder, colors: Iterable[tuple[Space, Components]]
) -> None:
    """Convert the base colors, and every Indexed entry, of the given colors."""
    requests: dict[CieSpec, set[Components]] = defaultdict(set)
    for space, components in colors:
        try:
            bases = _base_colors(space, components)
        except SpaceError:
            continue
        for base in bases:
            if base.spec is not None:
                requests[base.spec].add(base.components)
    table.load(requests, builder.data(requests))


def _base_colors(space: Space, components: Components) -> list[BaseColor]:
    bases: list[BaseColor] = []
    if isinstance(space, IndexedSpace):
        bases.extend(lookup_entry(space, index) for index in range(space.hival + 1))
    base = resolve_color(space, components)
    if base is not None:
        bases.append(base)
    return bases


def screen_color(table: ScreenTable, space: Space, components: Components) -> ColorValue | None:
    """Return the equivalent screen color, or None if the space or conversion failed.

    Raises SpaceError for colors that cannot be resolved; a color that paints nothing has no
    screen color either, which `has_no_own_color` distinguishes.
    """
    base = resolve_color(space, components)
    if base is None:
        return None
    if base.spec is None:
        return ColorValue(base.family, base.components)
    return table.screen(base.spec, base.components)


def paint_target(operation: PaintOperation, value: ColorValue, space: Space) -> ColorValue:
    """Apply the operation; targets of converted colors keep six decimal places.

    A converted screen color carries floating-point noise that would otherwise reach the
    written operands, and its contract is the screen tolerance.
    """
    target = operation.apply(value)
    if target == value or not cie_specs(space):
        return target
    return ColorValue(
        target.family,
        tuple(item.quantize(_PLACES, ROUND_HALF_EVEN).normalize() for item in target.components),
    )


def has_no_own_color(space: Space) -> bool:
    """Report whether colors of the space show no color of their own to edit.

    Separation and DeviceN colors that name only None paint nothing; a colored pattern shows
    the colors of its cell, which are edited in the cell.
    """
    return (isinstance(space, ColorantSpace) and space.function is None) or (
        isinstance(space, PatternSpace) and space.base is None
    )


def encode_color(table: ScreenTable, space: Space, target: ColorValue) -> Components | None:
    """Return components of the space whose screen color is the target, or None."""
    if isinstance(space, DeviceSpace):
        if space.default is not None:
            return table.encode(space.default, target)
        return target.components if target.family == space.family else None
    if isinstance(space, CieSpace):
        return table.encode(space.spec, target)
    if isinstance(space, PatternSpace):
        return None if space.base is None else encode_color(table, space.base, target)
    if isinstance(space, IndexedSpace):
        for index in range(space.hival + 1):
            entry = screen_color(table, space, (Decimal(index),))
            if (
                entry is not None
                and entry.family == target.family
                and all(
                    abs(actual - expected) <= SCREEN_TOLERANCE
                    for actual, expected in zip(entry.components, target.components, strict=True)
                )
            ):
                return (Decimal(index),)
    return None


@final
@dataclass(slots=True)
class _OpColor:
    space: Space | SpaceError
    components: Components | None
    value: ColorValue | None = None
    error: SpaceError | None = None


def numeric_spans(op: NativeColorOp) -> tuple[int, ...]:
    """Return the component operand spans; scn in a Pattern space ends with a name."""
    return op.operand_spans[:-1] if op.family == "Pattern" else op.operand_spans


def _components(page: NativePage, op: NativeColorOp) -> Components | None:
    try:
        return tuple(parse_number(page.spans[index].raw) for index in numeric_spans(op))
    except ValueError:
        return None


class ColorResolver:
    """Resolve the color space, screen color, and encodings of every native color op."""

    def __init__(self, decoder: IndependentContentDecoder | None, policy: InspectionPolicy) -> None:
        self.table = ScreenTable(policy)
        self._builder = SpaceBuilder(decoder) if decoder is not None else None
        self._ops: dict[tuple[int, int], _OpColor] = {}
        self._initial: dict[int, _OpColor] = {}
        self._scopes: dict[tuple[int, int], Resources] = {}

    @classmethod
    def build(  # noqa: PLR0913 - the pages, the operation, and the colors it adds
        cls,
        decoder: IndependentContentDecoder,
        pages: tuple[NativePage, ...],
        policy: InspectionPolicy,
        operation: PaintOperation,
        *,
        canvas: ColorValue | None = None,
        cmyk_profile: bytes | None = None,
        cmyk_conversion: CmykConversion = "profile",
    ) -> ColorResolver:
        """Resolve every color op, convert its colors, and encode the operation's targets.

        A canvas color is also encoded in each page's DefaultRGB space.
        """
        resolver = cls(decoder, policy)
        builder = SpaceBuilder(decoder, cmyk_profile, cmyk_conversion)
        resolver._builder = builder
        for page in pages:
            resolver._resolve_page(page, builder)
        colors = [
            (item.space, item.components)
            for item in (*resolver._ops.values(), *resolver._initial.values())
            if not isinstance(item.space, SpaceError) and item.components is not None
        ]
        load_colors(resolver.table, builder, colors)
        for item in (*resolver._ops.values(), *resolver._initial.values()):
            resolver._screen(item)
        resolver._prepare(operation, canvas)
        return resolver

    def _resolve_page(self, page: NativePage, builder: SpaceBuilder) -> None:
        scopes = self._page_scopes(page)
        index = page.page_index
        try:
            initial: Space | SpaceError = builder.device(scopes[0], "DeviceGray")
        except SpaceError as error:
            initial = error
        self._initial[index] = _OpColor(initial, (Decimal(0),))
        for number, op in enumerate(page.color_ops):
            space = self._op_space(page, number, op, scopes, builder)
            if isinstance(space, SpaceError):
                components = None
            elif op.op in _RESET_OPERATORS:
                components = initial_components(space)
            else:
                components = _components(page, op)
            self._check_family(op, space)
            self._ops[(index, number)] = _OpColor(space, components)

    def _page_scopes(self, page: NativePage) -> list[Resources]:
        """Return the resources of each invocation: its own, or its caller's."""
        assert self._builder is not None  # noqa: S101 - set before pages are resolved
        reader = self._builder.reader
        try:
            resources = _dictionary(resolved_get(reader.pages[page.page_index], "/Resources"))
        except PARSER_ERRORS as error:
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "cannot read page") from error
        scopes: list[Resources] = []
        for invocation in page.invocations:
            if invocation.parent < 0:
                scopes.append(resources)
                continue
            parent = scopes[invocation.parent]
            ref = IndirectObject(invocation.object_number, invocation.generation, reader)
            if invocation.kind == "type3_glyph":
                scopes.append(_glyph_resources(parent, ref))
            else:
                # An annotation appearance never inherits the page's resources.
                inherited = None if invocation.kind == "appearance" else parent
                scopes.append(_own_resources(_dictionary(ref), inherited))
            self._scopes[(page.page_index, len(scopes) - 1)] = scopes[-1]
        self._scopes[(page.page_index, 0)] = resources
        return scopes

    def _op_space(
        self,
        page: NativePage,
        number: int,
        op: NativeColorOp,
        scopes: list[Resources],
        builder: SpaceBuilder,
    ) -> Space | SpaceError:
        if op.op in _DEVICE_OPERATORS or op.op in _RESET_OPERATORS:
            return _selected_space(op, scopes[op.invocation], builder)
        if op.space_source == _INITIAL:
            return self._initial[page.page_index].space
        if op.space_source == number:
            return SpaceError(RejectionCode.UNSUPPORTED_COLOR_SPACE, "unsupported color operator")
        return self._ops[(page.page_index, op.space_source)].space

    @staticmethod
    def _check_family(op: NativeColorOp, space: Space | SpaceError) -> None:
        """Require the independent space to agree with the native family and profile."""
        if isinstance(space, SpaceError):
            return
        if family_name(space) != op.family:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "color space family differs from native"
            )
        stream = space.spec.stream if isinstance(space, CieSpace) else None
        if stream != (ObjectRef(*op.profile) if op.profile is not None else None):
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "ICC profile differs from native"
            )

    def _screen(self, item: _OpColor) -> None:
        if isinstance(item.space, SpaceError) or item.components is None:
            return
        try:
            item.value = screen_color(self.table, item.space, item.components)
        except SpaceError as error:
            item.error = error

    def _prepare(self, operation: PaintOperation, canvas: ColorValue | None) -> None:
        """Encode each changed color in its space and every target in the default spaces."""
        targets: dict[CieSpec, set[ColorValue]] = defaultdict(set)
        page_targets: dict[int, set[ColorValue]] = defaultdict(
            lambda: set() if canvas is None else {canvas}
        )
        for (page, _), item in self._ops.items():
            self._add_target(item, operation, targets, page_targets[page])
        for page, item in self._initial.items():
            self._add_target(item, operation, targets, page_targets[page])
        for (page, _), resources in self._scopes.items():
            for family in ("DeviceGray", "DeviceRGB"):
                try:
                    device = self._device(resources, family)
                except SpaceError:
                    continue
                if device.default is not None:
                    targets[device.default].update(page_targets[page])
        assert self._builder is not None  # noqa: S101 - set before pages are resolved
        self.table.prepare(targets, self._builder.data(targets))

    def _add_target(
        self,
        item: _OpColor,
        operation: PaintOperation,
        targets: dict[CieSpec, set[ColorValue]],
        page_targets: set[ColorValue],
    ) -> None:
        if item.value is None or isinstance(item.space, SpaceError):
            return
        target = paint_target(operation, item.value, item.space)
        if target == item.value:
            return
        page_targets.add(target)
        for spec in cie_specs(item.space):
            if not isinstance(item.space, (IndexedSpace, ColorantSpace)):
                targets[spec].add(target)

    def _device(self, resources: Resources, family: DeviceFamily) -> DeviceSpace:
        assert self._builder is not None  # noqa: S101 - set before pages are resolved
        return self._builder.device(resources, family)

    def _item(self, page: int, source: int) -> _OpColor:
        return self._initial[page] if source == _INITIAL else self._ops[(page, source)]

    def value(self, page: int, source: int) -> ColorValue | None:
        """Return the screen color that a color op, or the initial color, defines."""
        return self._item(page, source).value

    def rejection(self, page: int, source: int) -> ProfileRejection | None:
        """Return why a color has no screen color, if it should have one."""
        item = self._item(page, source)
        if isinstance(item.space, SpaceError):
            return ProfileRejection(item.space.code, str(item.space))
        if item.error is not None:
            return ProfileRejection(item.error.code, str(item.error))
        if item.value is not None or has_no_own_color(item.space) or item.components is None:
            return None
        rejected = (spec for spec in cie_specs(item.space) if spec in self.table.rejections)
        return next((self.table.rejections[spec] for spec in rejected), None)

    def encode(self, page: int, source: int, target: ColorValue) -> Components | None:
        """Return components of the color's own space that show the target, or None."""
        space = self._item(page, source).space
        if isinstance(space, SpaceError):
            return None
        return encode_color(self.table, space, target)

    def device_operands(self, page: int, invocation: int, target: ColorValue) -> Components | None:
        """Return operands of a g or rg setter that show the target in an invocation."""
        try:
            device = self._device(self._scopes[(page, invocation)], target.family)
        except SpaceError:
            return None
        return encode_color(self.table, device, target)

    def initial_restorable(self, page: int, invocation: int) -> bool:
        """Report whether `0 g` in the invocation selects the page's initial color."""
        try:
            here = self._device(self._scopes[(page, invocation)], "DeviceGray")
            start = self._device(self._scopes[(page, 0)], "DeviceGray")
        except SpaceError:
            return False
        return here == start

    def same_device_scope(self, page: int, first: int, second: int) -> bool:
        """Report whether two invocations remap device colors in the same way."""
        try:
            return all(
                self._device(self._scopes[(page, first)], family)
                == self._device(self._scopes[(page, second)], family)
                for family in ("DeviceGray", "DeviceRGB")
            )
        except SpaceError:
            return False

    def colorant(self, page: int, source: int) -> bool:
        """Report whether a color is a Separation or DeviceN color."""
        return isinstance(self._item(page, source).space, ColorantSpace)

    def overprint_sensitive(self, page: int, source: int) -> bool:
        """Report whether editing a color can change overprint: colorant and CMYK colors."""
        space = self._item(page, source).space
        return not isinstance(space, SpaceError) and overprint_sensitive(space)

    def specs(self, page: int, source: int) -> tuple[CieSpec, ...]:
        """Return the CIE-based spaces that a color converts through."""
        space = self._item(page, source).space
        return () if isinstance(space, SpaceError) else cie_specs(space)

    def space(self, page: int, source: int) -> Space | SpaceError:
        """Return the resolved space of a color op."""
        return self._item(page, source).space


def _selected_space(
    op: NativeColorOp, resources: Resources, builder: SpaceBuilder
) -> Space | SpaceError:
    """Resolve the space that a device color operator or cs selects."""
    try:
        if op.op in _DEVICE_OPERATORS:
            return builder.device(resources, _DEVICE_OPERATORS[op.op])
        if resources is None and op.resource not in _DEVICE_NAMES:
            return SpaceError(
                RejectionCode.UNSUPPORTED_COLOR_SPACE, "glyph resources are ambiguous"
            )
        return builder.named(resources, op.resource)
    except SpaceError as error:
        return error


def _glyph_resources(parent: Resources, glyph: IndirectObject) -> Resources:
    """Return the resources of the Type 3 font that owns a glyph, or None if ambiguous."""
    fonts = _dictionary(resolved_get(parent, "/Font")) if parent is not None else None
    owners = []
    for value in (fonts or DictionaryObject()).values():
        font = _dictionary(value)
        procs = _dictionary(resolved_get(font, "/CharProcs")) if font is not None else None
        if procs is not None and any(
            isinstance(proc, IndirectObject)
            and (proc.idnum, proc.generation) == (glyph.idnum, glyph.generation)
            for proc in procs.values()
        ):
            owners.append(_own_resources(font, parent))
    if not owners or any(owner is not owners[0] for owner in owners):
        return None
    return owners[0]
