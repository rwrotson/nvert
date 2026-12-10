import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, final

from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    PdfObject,
    StreamObject,
)

from nvert.services.pdf.colors import ColorValue, format_number
from nvert.services.pdf.entries import resolved_get, unresolved_get
from nvert.services.pdf.errors import TRANSFER_FUNCTION_MESSAGE, RejectionCode
from nvert.services.pdf.functions import FunctionError, parse_function, parse_program
from nvert.services.pdf.native import NativePage, NativeShading
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    Invert,
    Replace,
    TransformPolicy,
)
from nvert.services.pdf.resolve import lookup_name
from nvert.services.pdf.types import (
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
)
from nvert.services.pdf.writer import (
    _dictionary_entries,
    _entry,
    _object_entries,
    _open_source,
    _owner_resources,
    _raw_array_items,
    _raw_dict,
    _raw_entries_at,
    _referenced_value,
)

_MESH_TYPES: Final[frozenset[int]] = frozenset({4, 5, 6, 7})
_BITS_COMPONENT: Final[frozenset[int]] = frozenset({1, 2, 4, 8, 12, 16})
_BITS_COORDINATE: Final[frozenset[int]] = frozenset({1, 2, 4, 8, 12, 16, 24, 32})
_NUMBER: Final[re.Pattern[bytes]] = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
_MAX_FUNCTION_DEPTH: Final[int] = 8
_SAMPLED: Final[int] = 0
_EXPONENTIAL: Final[int] = 2
_STITCHING: Final[int] = 3
_CALCULATOR: Final[int] = 4
_SHADING_PATTERN: Final[int] = 2
_LATTICE_MESH: Final[int] = 5
_MIN_VERTICES_PER_ROW: Final[int] = 2


class ShadingError(ValueError):
    """Report why an executed shading cannot be changed exactly."""

    def __init__(self, code: RejectionCode, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ShadingResult:
    """Record object edits and shading callers selected across the document."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    direct: tuple[DirectShadingEdit, ...] = ()


@dataclass(frozen=True, slots=True)
class DirectShadingEdit:
    """Replace a direct shading in one selected resource scope."""

    page_index: int
    invocation: int
    name: str
    value: bytes


@final
@dataclass(frozen=True, slots=True)
class _FunctionRequest:
    inputs: int
    outputs: int
    target: tuple[Decimal, ...] | None
    depth: int = 0


@final
@dataclass(frozen=True, slots=True)
class _ShadingData:
    ref: ObjectRef
    value: DictionaryObject
    entries: tuple[tuple[bytes, bytes], ...]
    kind: int
    channels: int
    target: tuple[Decimal, ...] | None
    function: PdfObject | None


@final
@dataclass(frozen=True, slots=True)
class _FunctionData:
    kind: int
    value: DictionaryObject
    entries: tuple[tuple[bytes, bytes], ...]
    request: _FunctionRequest
    ref: ObjectRef | None


@final
@dataclass(slots=True)
class _UseCollection:
    flags: dict[ObjectRef, set[bool]] = field(default_factory=lambda: defaultdict(set))
    affected: set[int] = field(default_factory=set)
    failures: list[tuple[int, int, ShadingError]] = field(default_factory=list)


def _unsupported(message: str) -> ShadingError:
    return ShadingError(RejectionCode.UNSUPPORTED_SHADING, message)


def _resolved_entry(dictionary: DictionaryObject, key: str) -> PdfObject | None:
    """Return a dictionary entry with an indirect value resolved; dict.get keeps references."""
    value = dictionary.get(key)
    return value.get_object() if isinstance(value, IndirectObject) else value


def _number_array(raw: bytes, count: int) -> list[Decimal]:
    if not raw.startswith(b"[") or not raw.endswith(b"]"):
        raise _unsupported("shading numeric array is not direct")
    body = re.sub(rb"%[^\r\n]*", b"", raw[1:-1])
    whitespace = b"\x00\x09\x0a\x0c\x0d\x20"
    tokens = re.split(rb"[\x00\x09\x0a\x0c\x0d\x20]+", body.strip(whitespace))
    if len(tokens) != count or any(_NUMBER.fullmatch(token) is None for token in tokens):
        raise _unsupported("shading numeric array is invalid")
    return [Decimal(token.decode("ascii")) for token in tokens]


def _array(values: list[Decimal]) -> bytes:
    return b"[" + b" ".join(format_number(value) for value in values) + b"]"


def _map_values(values: list[Decimal], target: tuple[Decimal, ...] | None) -> list[Decimal]:
    if target is None:
        return [Decimal(1) - value for value in values]
    return [target[index % len(target)] for index in range(len(values))]


def _map_pairs(values: list[Decimal], target: tuple[Decimal, ...] | None) -> list[Decimal]:
    if target is None:
        return [Decimal(1) - value for value in values]
    return [target[index // 2] for index in range(len(values))]


def _range_values(values: list[Decimal], target: tuple[Decimal, ...] | None) -> list[Decimal]:
    if target is not None:
        return [target[index // 2] for index in range(len(values))]
    return [
        Decimal(1) - values[index + 1] if index % 2 == 0 else Decimal(1) - values[index - 1]
        for index in range(len(values))
    ]


class ShadingPlanner:
    """Build exact object revisions from independently resolved shading resources."""

    def __init__(
        self,
        source: bytes,
        inventory: DocumentInventory,
        policy: TransformPolicy,
        operation: ColorOperation,
    ) -> None:
        self._snapshot = _open_source(source, inventory.input_sha256, policy.inspection)
        self._reader = self._snapshot.decoder.reader
        self._inventory = inventory
        self._operation = operation
        self._selector = policy.selector
        self._edits: dict[ObjectRef, dict[str, bytes]] = defaultdict(dict)
        self._decoded: dict[ObjectRef, bytes] = {}
        self._shading_refs: set[ObjectRef] = set()
        self._shading_parents: set[ObjectRef] = set()
        self._function_refs: set[ObjectRef] = set()
        # Shading patterns whose direct shading may own the functions it references.
        self._nested_patterns: set[ObjectRef] = set()
        self._direct_edits: dict[tuple[int, int, str], bytes] = {}

    def _read(self, stream: StreamObject) -> bytes:
        ref = stream.indirect_reference
        if ref is None:
            raise _unsupported("function stream is not indirect")
        return self._snapshot.decoder.decode_stream(ObjectRef(ref.idnum, ref.generation))

    def _object(self, ref: ObjectRef) -> PdfObject:
        value = IndirectObject(ref.number, ref.generation, self._reader).get_object()
        if value is None:
            raise _unsupported("shading object is missing")
        return value

    def _merge(
        self, ref: ObjectRef, changes: dict[str, bytes], decoded: bytes | None = None
    ) -> None:
        if not changes and decoded is None:
            return
        previous = self._edits[ref]
        for name, value in changes.items():
            if name in previous and previous[name] != value:
                raise ShadingError(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    "shared resource needs different colors",
                )
            previous[name] = value
        if decoded is not None:
            if ref in self._decoded and self._decoded[ref] != decoded:
                raise ShadingError(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION, "shared stream needs different colors"
                )
            self._decoded[ref] = decoded

    def _function(
        self,
        value: PdfObject,
        raw: bytes,
        request: _FunctionRequest,
        *,
        inline_exponential: bool = False,
    ) -> bytes | None:
        if request.depth > _MAX_FUNCTION_DEPTH:
            raise _unsupported("function nesting is too deep")
        try:
            parsed = parse_function(value, self._read)
        except FunctionError as error:
            raise _unsupported(str(error)) from error
        if parsed.inputs != request.inputs or parsed.outputs != request.outputs:
            raise _unsupported("shading function dimensions differ")
        function = value.get_object()
        if not isinstance(function, DictionaryObject):
            raise _unsupported("function is not a dictionary")
        ref = self._function_ref(value, function)
        entries = _object_entries(self._snapshot, ref) if ref else _raw_entries_at(raw, 0)
        kind = resolved_get(function, "/FunctionType")
        if not isinstance(kind, int):
            raise _unsupported("function type is invalid")
        changes, decoded = self._function_changes(
            _FunctionData(kind, function, entries, request, ref)
        )
        if inline_exponential and ref is not None and kind == _EXPONENTIAL:
            return _raw_dict(entries, changes)
        if ref is None:
            return _raw_dict(entries, changes)
        self._function_refs.add(ref)
        self._merge(ref, changes, decoded)
        return None

    @staticmethod
    def _function_ref(value: PdfObject, function: DictionaryObject) -> ObjectRef | None:
        reference = (
            value
            if isinstance(value, IndirectObject)
            else getattr(function, "indirect_reference", None)
        )
        if isinstance(reference, IndirectObject):
            return ObjectRef(reference.idnum, reference.generation)
        return None

    def _function_changes(self, data: _FunctionData) -> tuple[dict[str, bytes], bytes | None]:
        changes = self._range_change(data.entries, data.request)
        decoded = None
        if data.kind == _SAMPLED:
            changes.update(self._sampled_change(data.entries, data.request))
        elif data.kind == _EXPONENTIAL:
            changes.update(self._exponential_change(data.entries, data.request))
        elif data.kind == _STITCHING:
            changes.update(self._stitching_children(data, data.request))
        elif data.kind == _CALCULATOR:
            decoded = self._calculator_data(data.value, data.ref, data.request)
        else:
            raise _unsupported("function type is unsupported")
        return changes, decoded

    @staticmethod
    def _range_change(
        entries: tuple[tuple[bytes, bytes], ...], request: _FunctionRequest
    ) -> dict[str, bytes]:
        range_raw = _entry(entries, "/Range")
        if range_raw is None:
            return {}
        values = _number_array(range_raw, 2 * request.outputs)
        return {"/Range": _array(_range_values(values, request.target))}

    @staticmethod
    def _sampled_change(
        entries: tuple[tuple[bytes, bytes], ...], request: _FunctionRequest
    ) -> dict[str, bytes]:
        range_raw = _entry(entries, "/Range")
        if range_raw is None:
            raise _unsupported("sampled function needs Range")
        decode_raw = _entry(entries, "/Decode") or range_raw
        values = _number_array(decode_raw, 2 * request.outputs)
        return {"/Decode": _array(_map_pairs(values, request.target))}

    @staticmethod
    def _exponential_change(
        entries: tuple[tuple[bytes, bytes], ...], request: _FunctionRequest
    ) -> dict[str, bytes]:
        first = _entry(entries, "/C0") or _array([Decimal(0)] * request.outputs)
        last = _entry(entries, "/C1") or _array([Decimal(1)] * request.outputs)
        return {
            "/C0": _array(_map_values(_number_array(first, request.outputs), request.target)),
            "/C1": _array(_map_values(_number_array(last, request.outputs), request.target)),
        }

    def _stitching_children(
        self, data: _FunctionData, request: _FunctionRequest
    ) -> dict[str, bytes]:
        """Plan each child; direct children are rewritten inside the /Functions array."""
        children = unresolved_get(data.value, "/Functions")
        if isinstance(children, IndirectObject):
            # The shared array is owned like a function, so its other users must be selected.
            self._function_refs.add(ObjectRef(children.idnum, children.generation))
            children = children.get_object()
        raw = _entry(data.entries, "/Functions")
        # Rewritten direct children replace an indirect array with a direct one.
        raw = None if raw is None else _referenced_value(self._snapshot, raw)
        if not isinstance(children, ArrayObject) or raw is None or not raw.startswith(b"["):
            raise _unsupported("stitching function children are not an array")
        items = _raw_array_items(raw)
        if len(items) != len(children):
            raise ShadingError(RejectionCode.PARSER_DISAGREEMENT, "stitching children differ")
        child_request = _FunctionRequest(1, request.outputs, request.target, request.depth + 1)
        updated = []
        for child, item in zip(children, items, strict=True):
            if not isinstance(child, IndirectObject) and not item.startswith(b"<<"):
                raise _unsupported("stitching function child is not a dictionary")
            inline = self._function(child, item, child_request)
            updated.append(item if inline is None else inline)
        if updated == list(items):
            return {}
        return {"/Functions": b"[" + b" ".join(updated) + b"]"}

    def _calculator_data(
        self, function: DictionaryObject, ref: ObjectRef | None, request: _FunctionRequest
    ) -> bytes:
        if ref is None or not isinstance(function, StreamObject):
            raise _unsupported("calculator function is not an indirect stream")
        program = self._read(function)
        try:
            parse_program(program)
        except FunctionError as error:
            raise _unsupported(str(error)) from error
        body = program.rstrip()
        if not body.endswith(b"}"):
            raise _unsupported("calculator function has no closing brace")
        if request.target is None:
            suffix = (
                b" 1 exch sub " + str(request.outputs).encode() + b" -1 roll"
            ) * request.outputs
        else:
            suffix = (
                b" pop" * request.outputs
                + b" "
                + b" ".join(format_number(item) for item in request.target)
            )
        return body[:-1] + suffix + b" }"

    def _resource_scope(
        self, page: NativePage, use: NativeShading
    ) -> tuple[DictionaryObject, ObjectRef]:
        index = use.invocation
        while index >= 0:
            invocation = page.invocations[index]
            ref = (
                self._inventory.page_refs[page.page_index]
                if index == 0
                else ObjectRef(invocation.object_number, invocation.generation)
            )
            owner = self._object(ref)
            if not isinstance(owner, DictionaryObject):
                raise _unsupported("shading invocation has no dictionary")
            resources = _resolved_entry(owner, "/Resources")
            if isinstance(resources, DictionaryObject):
                return resources, ref
            if index == 0:
                return self._inherited_resources(owner)
            index = invocation.parent
        raise _unsupported("shading scope has no resources")

    def _inherited_resources(self, page: DictionaryObject) -> tuple[DictionaryObject, ObjectRef]:
        """Return the resources a page inherits and the page tree node that holds them."""
        seen: set[ObjectRef] = set()
        node = page
        while True:
            parent = node.raw_get("/Parent") if "/Parent" in node else None
            if not isinstance(parent, IndirectObject):
                raise _unsupported("shading scope has no resources")
            ref = ObjectRef(parent.idnum, parent.generation)
            if ref in seen:
                raise _unsupported("shading scope has no resources")
            seen.add(ref)
            ancestor = self._object(ref)
            if not isinstance(ancestor, DictionaryObject):
                raise _unsupported("shading scope has no resources")
            node = ancestor
            resources = _resolved_entry(node, "/Resources")
            if isinstance(resources, DictionaryObject):
                return resources, ref

    def _resources(self, page: NativePage, use: NativeShading) -> DictionaryObject:
        return self._resource_scope(page, use)[0]

    def _resolve(self, page: NativePage, use: NativeShading) -> tuple[ObjectRef, DictionaryObject]:
        resources = self._resources(page, use)
        category = "/Pattern" if use.kind == "pattern" else "/Shading"
        entries = _resolved_entry(resources, category)
        entry = lookup_name(
            entries if isinstance(entries, DictionaryObject) else None, use.resource
        )
        if not isinstance(entry, IndirectObject):
            if (
                use.kind == "direct"
                and isinstance(entry, DictionaryObject)
                and not isinstance(entry, StreamObject)
                and use.shading == (0, 0)
            ):
                return ObjectRef(0, 0), entry
            raise _unsupported("shading resource is not indirect")
        if use.kind == "pattern":
            pattern_ref, nested = self._pattern_shading(use, entry)
            if not isinstance(nested, IndirectObject):
                # A direct shading is revised through its pattern.
                return pattern_ref, nested
            entry = nested
        ref = ObjectRef(entry.idnum, entry.generation)
        if use.shading != (ref.number, ref.generation):
            raise ShadingError(RejectionCode.PARSER_DISAGREEMENT, "shading resource differs")
        shading = entry.get_object()
        if not isinstance(shading, DictionaryObject):
            raise _unsupported("shading is not a dictionary")
        return ref, shading

    @staticmethod
    def _pattern_shading(
        use: NativeShading, entry: IndirectObject
    ) -> tuple[ObjectRef, IndirectObject | DictionaryObject]:
        """Return a shading pattern and its indirect or direct shading."""
        if use.pattern != (entry.idnum, entry.generation):
            raise ShadingError(RejectionCode.PARSER_DISAGREEMENT, "shading pattern differs")
        pattern = entry.get_object()
        if (
            not isinstance(pattern, DictionaryObject)
            or resolved_get(pattern, "/PatternType") != _SHADING_PATTERN
        ):
            raise _unsupported("shading pattern is invalid")
        shading = pattern.raw_get("/Shading")
        direct = isinstance(shading, DictionaryObject) and not isinstance(shading, StreamObject)
        if direct and use.shading == (0, 0):
            return ObjectRef(entry.idnum, entry.generation), shading
        if not isinstance(shading, IndirectObject):
            raise _unsupported("pattern shading is not indirect")
        return ObjectRef(entry.idnum, entry.generation), shading

    def _space(
        self, resources: DictionaryObject, shading: DictionaryObject
    ) -> tuple[int, tuple[Decimal, ...] | None]:
        space = _resolved_entry(shading, "/ColorSpace")
        if not isinstance(space, NameObject) or space not in ("/DeviceGray", "/DeviceRGB"):
            raise _unsupported("shading color space is not affine screen color")
        default = "/DefaultGray" if space == "/DeviceGray" else "/DefaultRGB"
        color_resources = _resolved_entry(resources, "/ColorSpace")
        if isinstance(color_resources, DictionaryObject) and default in color_resources:
            raise _unsupported("default color space remaps shading colors")
        channels = 1 if space == "/DeviceGray" else 3
        operation = self._operation
        if isinstance(operation, Replace):
            raise ShadingError(
                RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                "selective gradient replacement is not exact",
            )
        if isinstance(operation, Background):
            raise _unsupported("background operation does not select shadings")
        if isinstance(operation, Invert):
            return channels, None
        value = ColorValue.from_rgb8(
            operation.target, "DeviceGray" if channels == 1 else "DeviceRGB"
        )
        if len(value.components) != channels:
            raise ShadingError(
                RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                "target is not representable in shading color space",
            )
        return channels, value.components

    def _shading_entries(self, ref: ObjectRef, nested: bool) -> tuple[tuple[bytes, bytes], ...]:
        """Return the raw entries of a shading object or of a pattern's direct shading."""
        entries = _object_entries(self._snapshot, ref)
        if not nested:
            return entries
        raw = _entry(entries, "/Shading")
        if raw is None or not raw.startswith(b"<<"):
            raise _unsupported("pattern shading is not a direct dictionary")
        return _raw_entries_at(raw, 0)

    def _direct_entries(
        self, page: NativePage, use: NativeShading
    ) -> tuple[tuple[bytes, bytes], ...]:
        owner = self._resource_scope(page, use)[1]
        page_ref = self._inventory.page_refs[page.page_index]
        forms = {
            item.stream
            for item in self._inventory.resource_streams
            if item.kind in {"form", "appearance"}
        }
        if (
            owner != page_ref
            and owner not in forms
            and owner in {item.stream for item in self._inventory.resource_streams}
        ):
            raise _unsupported("direct shading in this resource scope cannot be isolated")
        owner = owner if owner in forms else page_ref
        resources = _owner_resources(self._snapshot, owner)
        raw_category = _entry(resources, "/Shading")
        if raw_category is None:
            raise _unsupported("shading resource category is missing")
        category = _dictionary_entries(self._snapshot, raw_category, 0)
        raw = _entry(category, use.resource.decode("latin-1"))
        if raw is None or not raw.startswith(b"<<"):
            raise _unsupported("direct shading dictionary is not direct")
        return _raw_entries_at(raw, 0)

    def _direct_scope_index(self, page: NativePage, use: NativeShading) -> int:
        owner = self._resource_scope(page, use)[1]
        index = use.invocation
        while index > 0:
            invocation = page.invocations[index]
            if (invocation.object_number, invocation.generation) == (
                owner.number,
                owner.generation,
            ):
                return index
            index = invocation.parent
        return 0

    def _transform(self, page: NativePage, use: NativeShading) -> ObjectRef:
        # Constant alpha, soft masks, and groups composite affinely, overprint has no effect
        # in Gray and RGB, and Device spaces ignore the rendering intent.
        resources = self._resources(page, use)
        ref, shading = self._resolve(page, use)
        direct = ref.number == 0
        nested = use.shading == (0, 0) and not direct
        if direct:
            pass
        elif nested:
            self._nested_patterns.add(ref)
        else:
            self._shading_refs.add(ref)
            self._shading_parents.add(self._shading_parent(page, use, resources))
        channels, target = self._space(resources, shading)
        kind = resolved_get(shading, "/ShadingType")
        if not isinstance(kind, int) or kind not in range(1, 8):
            raise _unsupported("shading type is invalid")
        data = _ShadingData(
            ref,
            shading,
            self._direct_entries(page, use) if direct else self._shading_entries(ref, nested),
            kind,
            channels,
            target,
            shading.raw_get("/Function") if "/Function" in shading else None,
        )
        if kind not in _MESH_TYPES and data.function is None:
            raise _unsupported("function shading has no Function")
        changes = self._mesh_change(data) if kind in _MESH_TYPES else {}
        changes.update(self._function_entry(data))
        changes.update(self._background_change(data))
        if nested and changes:
            changes = {"/Shading": _raw_dict(data.entries, changes)}
        if direct:
            key = (
                page.page_index,
                self._direct_scope_index(page, use),
                use.resource.decode("latin-1"),
            )
            value = _raw_dict(data.entries, changes)
            previous = self._direct_edits.setdefault(key, value)
            if previous != value:
                raise ShadingError(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    "one scope needs different direct shading colors",
                )
        else:
            self._merge(ref, changes)
        return ref

    def _shading_parent(
        self, page: NativePage, use: NativeShading, resources: DictionaryObject
    ) -> ObjectRef:
        if use.kind == "pattern" and use.pattern is not None:
            return ObjectRef(*use.pattern)
        raw_category = resources.raw_get("/Shading") if "/Shading" in resources else None
        if isinstance(raw_category, IndirectObject):
            return ObjectRef(raw_category.idnum, raw_category.generation)
        category = _resolved_entry(resources, "/Shading")
        for value in (category, resources):
            reference = getattr(value, "indirect_reference", None)
            if isinstance(reference, IndirectObject):
                return ObjectRef(reference.idnum, reference.generation)
        return self._resource_scope(page, use)[1]

    @staticmethod
    def _mesh_change(data: _ShadingData) -> dict[str, bytes]:
        shading = data.value
        if not isinstance(shading, StreamObject):
            raise _unsupported("mesh shading is not a stream")
        if (
            resolved_get(shading, "/BitsPerCoordinate") not in _BITS_COORDINATE
            or resolved_get(shading, "/BitsPerComponent") not in _BITS_COMPONENT
        ):
            raise _unsupported("mesh bit widths are unsupported")
        if data.kind in (4, 6, 7) and resolved_get(shading, "/BitsPerFlag") not in (2, 4, 8):
            raise _unsupported("mesh flag width is unsupported")
        vertices_per_row = resolved_get(shading, "/VerticesPerRow")
        if data.kind == _LATTICE_MESH and (
            not isinstance(vertices_per_row, int) or vertices_per_row < _MIN_VERTICES_PER_ROW
        ):
            raise _unsupported("mesh row width is invalid")
        raw_decode = _entry(data.entries, "/Decode")
        if raw_decode is None:
            raise _unsupported("mesh shading has no Decode")
        count = 6 if data.function is not None else 4 + 2 * data.channels
        decoded = _number_array(raw_decode, count)
        if data.function is not None:
            return {}
        return {"/Decode": _array([*decoded[:4], *_map_pairs(decoded[4:], data.target)])}

    def _function_entry(self, data: _ShadingData) -> dict[str, bytes]:
        function = data.function
        if function is None:
            return {}
        inputs = 2 if data.kind == 1 else 1
        raw_function = _entry(data.entries, "/Function")
        if raw_function is None:
            raise _unsupported("function entry is missing")
        if isinstance(function, ArrayObject):
            inline = self._function_array(
                function,
                inputs,
                data.channels,
                data.target,
                inline_exponential=data.ref.number == 0,
            )
            return {} if inline is None else {"/Function": inline}
        request = _FunctionRequest(inputs, data.channels, data.target)
        inline = self._function(
            function,
            raw_function,
            request,
            inline_exponential=data.ref.number == 0,
        )
        return {} if inline is None else {"/Function": inline}

    def _function_array(
        self,
        functions: ArrayObject,
        inputs: int,
        channels: int,
        target: tuple[Decimal, ...] | None,
        *,
        inline_exponential: bool = False,
    ) -> bytes | None:
        if len(functions) != channels or any(
            not isinstance(item, IndirectObject) for item in functions
        ):
            raise _unsupported("function array needs indirect scalar functions")
        updated = []
        for index, item in enumerate(functions):
            if (
                inline_exponential
                and resolved_get(item.get_object(), "/FunctionType") != _EXPONENTIAL
            ):
                raise _unsupported("direct shading function array needs type-2 functions")
            child_target = None if target is None else (target[index],)
            inline = self._function(
                item,
                b"",
                _FunctionRequest(inputs, 1, child_target),
                inline_exponential=inline_exponential,
            )
            if inline is not None:
                updated.append(inline)
        return b"[" + b" ".join(updated) + b"]" if inline_exponential else None

    @staticmethod
    def _background_change(data: _ShadingData) -> dict[str, bytes]:
        raw = _entry(data.entries, "/Background")
        if raw is None:
            return {}
        values = _number_array(raw, data.channels)
        return {"/Background": _array(_map_values(values, data.target))}

    def _selected(self, use: NativeShading, paints: dict[tuple[int, int], str]) -> bool:
        if (
            use.protected_role
            or isinstance(self._operation, Background)
            or not self._selector.shadings
        ):
            return False
        if use.kind == "direct":
            return True
        kind = paints.get((use.invocation, use.operator_span))
        return kind is not None and self._selector.selects(kind)

    @staticmethod
    def _references(value: PdfObject) -> set[ObjectRef]:
        """Find indirect references inside one object without following them."""
        found: set[ObjectRef] = set()
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, IndirectObject):
                found.add(ObjectRef(item.idnum, item.generation))
            elif isinstance(item, DictionaryObject):
                pending.extend(item.raw_get(key) for key in item)
            elif isinstance(item, ArrayObject):
                pending.extend(item)
        return found

    def _binding_containers(self) -> set[ObjectRef]:
        """Return page, Form, and pattern resource dictionaries and their shading categories.

        Native interpretation records every executed use, so a binding that no content executes
        cannot render; AcroForm /DR resources stay excluded because viewers may regenerate
        appearances from them.
        """
        containers: set[ObjectRef] = set()
        owners = [
            (item.page if item.dictionary is None else item.dictionary, item.dictionary)
            for item in self._inventory.page_resources
        ] + [
            (item.stream if item.dictionary is None else item.dictionary, item.dictionary)
            for item in self._inventory.resource_streams
        ]
        for container, dictionary in owners:
            containers.add(container)
            owner = self._object(container)
            resources = (
                owner
                if dictionary is not None
                else resolved_get(owner, "/Resources")
                if isinstance(owner, DictionaryObject)
                else None
            )
            if not isinstance(resources, DictionaryObject):
                continue
            for category in ("/Shading", "/Pattern"):
                value = unresolved_get(resources, category)
                if isinstance(value, IndirectObject):
                    containers.add(ObjectRef(value.idnum, value.generation))
        return containers

    def _check_function_ownership(self) -> None:
        """Reject a rewritten function that another PDF feature also references."""
        if not self._function_refs and not self._shading_refs:
            return
        allowed = self._function_refs | self._shading_refs | self._nested_patterns
        bindings = self._binding_containers()
        for parent in self._inventory.reachable_refs:
            refs = self._references(self._object(parent))
            shared = refs & self._function_refs if parent not in allowed else set()
            if shared:
                function = min(shared, key=lambda ref: ref.number)
                raise ShadingError(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    f"function {function} is shared outside a shading",
                )
            shadings = (
                refs & self._shading_refs
                if parent not in self._shading_parents and parent not in bindings
                else set()
            )
            if shadings:
                shading = min(shadings, key=lambda ref: ref.number)
                raise ShadingError(
                    RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                    f"shading {shading} is shared outside selected resources",
                )

    def _add_use(
        self,
        page: NativePage,
        use: NativeShading,
        paints: dict[tuple[int, int], str],
        collected: _UseCollection,
    ) -> None:
        chosen = self._selected(use, paints)
        try:
            ref, _ = self._resolve(page, use)
            if ref.number != 0:
                collected.flags[ref].add(chosen)
            if chosen:
                if use.transfer_function:
                    raise ShadingError(
                        RejectionCode.UNSUPPORTED_COLOR_CHANGE,
                        TRANSFER_FUNCTION_MESSAGE,
                    )
                self._transform(page, use)
                collected.affected.add(page.page_index)
        except ShadingError as error:
            collected.failures.append((page.page_index, use.operator_span, error))

    def _revisions(self) -> tuple[ObjectRevision, ...]:
        revisions = []
        for ref, changes in sorted(
            self._edits.items(), key=lambda item: (item[0].number, item[0].generation)
        ):
            obj = self._object(ref)
            original = (
                self._snapshot.decoder.decode_stream(ref) if isinstance(obj, StreamObject) else None
            )
            decoded = self._decoded.get(ref, original)
            revisions.append(
                ObjectRevision(
                    ref,
                    tuple(sorted(changes.items())),
                    hashlib.sha256(original).hexdigest() if original is not None else None,
                    decoded,
                )
            )
        return tuple(revisions)

    def plan(
        self, pages: tuple[NativePage, ...]
    ) -> tuple[ShadingResult, tuple[tuple[int, int, ShadingError], ...]]:
        """Transform selected uses and reject conflicting uses of one shared resource."""
        collected = _UseCollection()
        for page in pages:
            paints = {(paint.invocation, paint.operator_span): paint.kind for paint in page.paints}
            for use in page.shadings:
                self._add_use(page, use, paints, collected)
        for ref, choices in collected.flags.items():
            if len(choices) > 1:
                collected.failures.append(
                    (
                        0,
                        0,
                        ShadingError(
                            RejectionCode.UNSAFE_RESOURCE_ISOLATION,
                            f"shading {ref} has selected and unselected uses",
                        ),
                    )
                )
        if not collected.failures:
            try:
                self._check_function_ownership()
            except ShadingError as error:
                collected.failures.append((0, 0, error))
        revisions = self._revisions() if not collected.failures else ()
        return (
            ShadingResult(
                revisions,
                tuple(sorted(collected.affected)),
                tuple(
                    DirectShadingEdit(*key, value)
                    for key, value in sorted(self._direct_edits.items())
                )
                if not collected.failures
                else (),
            ),
            tuple(collected.failures),
        )


def plan_shadings(
    source: bytes,
    inventory: DocumentInventory,
    operation: ColorOperation,
    policy: TransformPolicy,
    pages: tuple[NativePage, ...],
) -> tuple[ShadingResult, tuple[tuple[int, int, ShadingError], ...]]:
    """Plan exact shading object edits only when the native worker found uses."""
    if not any(page.shadings for page in pages):
        return ShadingResult((), ()), ()
    return ShadingPlanner(source, inventory, policy, operation).plan(pages)
