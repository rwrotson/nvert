import hashlib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from pypdf.generic import DictionaryObject, IndirectObject, StreamObject

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, parse_number
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.operations import Background, ColorOperation, TransformPolicy
from nvert.services.pdf_v2.types import (
    AnnotationInventory,
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
)

_MIN_PAINT_TOKENS = 8
_MAX_APPEARANCE_PAINTS = 16
_MAX_PATH_SEGMENTS = 16
_RECTANGLE_TOKENS = 5
_MIN_CONTOUR_TOKENS = 6
_LINE_TOKENS = 3
_CURVE_TOKENS = 7
_FILL_PAINTS = frozenset({b"f", b"f*"})
_STROKE_PAINTS = frozenset({b"S", b"s"})
_PAINTS = _FILL_PAINTS | _STROKE_PAINTS


@dataclass(frozen=True, slots=True)
class AppearanceEdits:
    """Collect revised appearance streams and their page uses."""

    revisions: tuple[ObjectRevision, ...]
    qualified_refs: frozenset[ObjectRef]
    affected_pages: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class AppearanceRoles:
    """Record appearance sharing and device color remapping."""

    use_counts: Mapping[ObjectRef, int]
    protected: frozenset[ObjectRef]
    remapped: bool


@dataclass(frozen=True, slots=True)
class AppearancePaint:
    """Represent one device color followed by one simple path paint."""

    color: ColorValue
    geometry: tuple[bytes, ...]
    paint: bytes

    def render(self, color: ColorValue) -> bytes:
        """Write the same path and paint with the requested color."""
        operator = b"g" if color.family == "DeviceGray" else b"rg"
        if self.paint in _STROKE_PAINTS:
            operator = operator.upper()
        tokens = (color.operands(), operator, *self.geometry, self.paint)
        return b" ".join(tokens)


@dataclass(frozen=True, slots=True)
class AppearanceProgram:
    """Represent a bounded sequence of independent simple path paints."""

    paints: tuple[AppearancePaint, ...]
    wrapped: bool

    def render(self, colors: tuple[ColorValue, ...]) -> bytes:
        """Write each path with its requested color."""
        if len(colors) != len(self.paints):
            raise ValueError("appearance color count differs from paint count")
        tokens = tuple(
            paint.render(color) for paint, color in zip(self.paints, colors, strict=True)
        )
        return b" ".join((b"q", *tokens, b"Q") if self.wrapped else tokens)


def _rectangles(tokens: list[bytes]) -> None:
    offset = 0
    segments = 0
    while offset + _RECTANGLE_TOKENS <= len(tokens) and tokens[offset + 4] == b"re":
        for item in tokens[offset : offset + 4]:
            parse_number(item)
        offset += _RECTANGLE_TOKENS
        segments += 1
    if offset != len(tokens) or segments > _MAX_PATH_SEGMENTS:
        raise ValueError("appearance has unsupported rectangle geometry")


def _segment_size(tokens: list[bytes], offset: int) -> int:
    if offset + _LINE_TOKENS <= len(tokens) and tokens[offset + 2] == b"l":
        return _LINE_TOKENS
    if offset + _CURVE_TOKENS <= len(tokens) and tokens[offset + 6] == b"c":
        return _CURVE_TOKENS
    raise ValueError("appearance has unsupported path segment")


def _contour(tokens: list[bytes]) -> None:
    if len(tokens) < _MIN_CONTOUR_TOKENS or tokens[2] != b"m":
        raise ValueError("appearance has unsupported path geometry")
    parse_number(tokens[0])
    parse_number(tokens[1])
    offset = _LINE_TOKENS
    segments = 0
    while offset < len(tokens) and tokens[offset] != b"h":
        size = _segment_size(tokens, offset)
        for item in tokens[offset : offset + size - 1]:
            parse_number(item)
        offset += size
        segments += 1
    if offset < len(tokens):
        if offset + 1 != len(tokens):
            raise ValueError("appearance has unsupported path closure")
        offset += 1
    if offset != len(tokens) or not segments:
        raise ValueError("appearance has unsupported path geometry")
    if segments > _MAX_PATH_SEGMENTS:
        raise ValueError("appearance has too many path segments")


def _path_geometry(tokens: list[bytes]) -> tuple[bytes, ...]:
    if not tokens:
        raise ValueError("appearance path has no geometry")
    if len(tokens) >= _RECTANGLE_TOKENS and tokens[4] == b"re":
        _rectangles(tokens)
    else:
        _contour(tokens)
    return tuple(tokens)


def _parse_paint(tokens: list[bytes]) -> AppearancePaint:
    if len(tokens) < _MIN_PAINT_TOKENS:
        raise ValueError("appearance is not a qualified path paint")
    channels = 1 if tokens[1] in (b"g", b"G") else 3
    operator = tokens[channels]
    paint = tokens[-1]
    if paint not in _PAINTS:
        raise ValueError("appearance has unsupported paint instructions")
    expected_operator = (
        (b"G" if channels == 1 else b"RG")
        if paint in _STROKE_PAINTS
        else (b"g" if channels == 1 else b"rg")
    )
    if operator != expected_operator:
        raise ValueError("appearance has unsupported paint instructions")
    try:
        components = tuple(parse_number(item) for item in tokens[:channels])
        geometry = _path_geometry(tokens[channels + 1 : -1])
    except ValueError as error:
        raise ValueError("appearance has invalid numeric operands") from error
    if paint in _FILL_PAINTS and b"re" not in geometry and geometry[-1] != b"h":
        raise ValueError("appearance has an open filled path")
    if any(not 0 <= item <= 1 for item in components):
        raise ValueError("appearance color is outside [0, 1]")
    family: ColorFamily = "DeviceGray" if channels == 1 else "DeviceRGB"
    return AppearancePaint(ColorValue(family, components), geometry, paint)


def parse_appearance(data: bytes) -> AppearanceProgram:
    """Parse up to sixteen canonical independent device path paints."""
    tokens = data.split(b" ")
    if data != b" ".join(tokens) or b"" in tokens:
        raise ValueError("appearance is not a canonical path paint")
    wrapped = tokens[0] == b"q" and tokens[-1] == b"Q"
    if wrapped:
        tokens = tokens[1:-1]
    paints = []
    start = 0
    for index, token in enumerate(tokens):
        if token not in _PAINTS:
            continue
        paints.append(_parse_paint(tokens[start : index + 1]))
        if len(paints) > _MAX_APPEARANCE_PAINTS:
            raise ValueError("appearance has too many path paints")
        start = index + 1
    if not paints or start != len(tokens):
        raise ValueError("appearance has unsupported paint instructions")
    return AppearanceProgram(tuple(paints), wrapped)


def appearance_ref_roles(inventory: DocumentInventory) -> AppearanceRoles:
    """Count appearance uses and identify streams used by other surfaces."""
    use_counts = Counter(
        use.stream
        for page in inventory.page_annotations
        for annotation in page.annotations
        for use in annotation.appearances
    )
    protected = {ref for contents in inventory.page_contents for ref in contents.streams}
    protected.update(inventory.glyph_streams)
    protected.update(
        binding.target
        for resources in inventory.page_resources
        for binding in resources.bindings
        if binding.target is not None
    )
    protected.update(
        binding.target
        for resources in inventory.resource_streams
        for binding in resources.bindings
        if binding.target is not None
    )
    remapped = inventory.catalog_features.output_intents or any(
        binding.category == "/ColorSpace" and binding.name in ("/DefaultGray", "/DefaultRGB")
        for resources in inventory.page_resources
        for binding in resources.bindings
    )
    return AppearanceRoles(use_counts, frozenset(protected), remapped)


def qualified_appearance(
    decoder: IndependentContentDecoder,
    annotation: AnnotationInventory,
    stream_ref: ObjectRef,
    roles: AppearanceRoles,
) -> AppearanceProgram:
    """Validate one static annotation appearance and parse its paint."""
    kinds = tuple(sorted({use.kind for use in annotation.appearances}))
    normal_states = tuple(use.state for use in annotation.appearances if use.kind == "/N")
    state_maps = any(use.state is not None for use in annotation.appearances)
    if (
        annotation.subtype not in ("/Link", "/Square", "/Circle")
        or "/N" not in kinds
        or annotation.appearance_entries != kinds
        or not any(use.stream == stream_ref for use in annotation.appearances)
        or set(annotation.color_entries)
        - ({"/C"} if annotation.subtype == "/Link" else {"/C", "/IC"})
        or (
            state_maps
            and (
                annotation.appearance_state not in normal_states
                or any(use.state is None for use in annotation.appearances)
                or any(
                    tuple(use.state for use in annotation.appearances if use.kind == kind)
                    != normal_states
                    for kind in kinds
                )
            )
        )
        or (
            not state_maps
            and (
                annotation.appearance_state is not None or len(annotation.appearances) != len(kinds)
            )
        )
    ):
        raise ValueError("appearance is not a static annotation state stream")
    if roles.use_counts[stream_ref] != 1 or stream_ref in roles.protected:
        raise ValueError("appearance stream is shared with another use")
    if roles.remapped:
        raise ValueError("appearance device color may be remapped by a profile")
    node = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoder.reader
    ).get_object()
    stream = IndirectObject(stream_ref.number, stream_ref.generation, decoder.reader).get_object()
    action = node.get("/A") if isinstance(node, DictionaryObject) else None
    if (
        not isinstance(node, DictionaryObject)
        or "/AA" in node
        or ("/AS" in node) != state_maps
        or "/OC" in node
        or (isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript")
        or not isinstance(stream, StreamObject)
        or stream.get("/Subtype") != "/Form"
        or any(key in stream for key in ("/Resources", "/Group", "/Matrix", "/OC"))
    ):
        raise ValueError("appearance has dynamic or unsupported resources")
    return parse_appearance(decoder.decode_stream(stream_ref))


def plan_appearances(
    source: bytes, inventory: DocumentInventory, operation: ColorOperation, policy: TransformPolicy
) -> AppearanceEdits:
    """Recolor qualified painted annotation appearances."""
    decoder = IndependentContentDecoder(source, inventory, policy=policy.inspection)
    roles = appearance_ref_roles(inventory)
    revisions = []
    qualified = set()
    affected = []
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            for use in annotation.appearances:
                if isinstance(operation, Background) or not policy.selector.paths:
                    continue
                try:
                    program = qualified_appearance(decoder, annotation, use.stream, roles)
                except ValueError:
                    continue
                qualified.add(use.stream)
                targets = tuple(operation.apply(paint.color) for paint in program.paints)
                if any(
                    target != paint.color
                    for target, paint in zip(targets, program.paints, strict=True)
                ):
                    data = decoder.decode_stream(use.stream)
                    revisions.append(
                        ObjectRevision(
                            use.stream,
                            (),
                            hashlib.sha256(data).hexdigest(),
                            program.render(targets),
                        )
                    )
                    affected.append(page_index)
    return AppearanceEdits(tuple(revisions), frozenset(qualified), tuple(sorted(set(affected))))
