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
class AppearanceProgram:
    """Represent one device color followed by one simple path paint."""

    color: ColorValue
    geometry: tuple[bytes, ...]
    paint: bytes
    wrapped: bool

    def render(self, color: ColorValue) -> bytes:
        """Write the same rectangle and paint with the requested color."""
        operator = b"g" if color.family == "DeviceGray" else b"rg"
        if self.paint == b"S":
            operator = operator.upper()
        tokens = (color.operands(), operator, *self.geometry, self.paint)
        return b" ".join((b"q", *tokens, b"Q") if self.wrapped else tokens)


def _path_geometry(tokens: list[bytes], channels: int, *, rectangle: bool) -> tuple[bytes, ...]:
    geometry = tuple(tokens[channels + 1 : -1])
    if not rectangle and geometry[2] != b"m":
        raise ValueError("appearance has unsupported line geometry")
    numeric = geometry[:-1] if rectangle else (geometry[0], geometry[1], geometry[3], geometry[4])
    for item in numeric:
        parse_number(item)
    return geometry


def parse_appearance(data: bytes) -> AppearanceProgram:
    """Parse a canonical single-rectangle or single-line device paint."""
    tokens = data.split(b" ")
    if data != b" ".join(tokens):
        raise ValueError("appearance is not a canonical path paint")
    wrapped = tokens[0] == b"q" and tokens[-1] == b"Q"
    if wrapped:
        tokens = tokens[1:-1]
    rectangle = len(tokens) in (8, 10) and tokens[-2] == b"re"
    line = len(tokens) in (9, 11) and tokens[-2] == b"l"
    if not rectangle and not line:
        raise ValueError("appearance is not a single rectangle or line paint")
    channels = len(tokens) - (7 if rectangle else 8)
    operator = tokens[channels]
    paint = tokens[-1]
    if paint not in ((b"f", b"S") if rectangle else (b"S",)) or operator != {
        (1, b"f"): b"g",
        (1, b"S"): b"G",
        (3, b"f"): b"rg",
        (3, b"S"): b"RG",
    }.get((channels, paint)):
        raise ValueError("appearance has unsupported paint instructions")
    try:
        components = tuple(parse_number(item) for item in tokens[:channels])
        geometry = _path_geometry(tokens, channels, rectangle=rectangle)
    except ValueError as error:
        raise ValueError("appearance has invalid numeric operands") from error
    if any(not 0 <= item <= 1 for item in components):
        raise ValueError("appearance color is outside [0, 1]")
    family: ColorFamily = "DeviceGray" if channels == 1 else "DeviceRGB"
    return AppearanceProgram(ColorValue(family, components), geometry, paint, wrapped)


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
                target = operation.apply(program.color)
                if target != program.color:
                    data = decoder.decode_stream(use.stream)
                    revisions.append(
                        ObjectRevision(
                            use.stream, (), hashlib.sha256(data).hexdigest(), program.render(target)
                        )
                    )
                    affected.append(page_index)
    return AppearanceEdits(tuple(revisions), frozenset(qualified), tuple(sorted(set(affected))))
