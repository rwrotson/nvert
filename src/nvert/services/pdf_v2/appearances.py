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
class AppearanceProgram:
    """Represent one device color followed by one rectangular paint."""

    color: ColorValue
    geometry: tuple[bytes, ...]
    paint: bytes

    def render(self, color: ColorValue) -> bytes:
        """Write the same rectangle and paint with the requested color."""
        operator = b"g" if color.family == "DeviceGray" else b"rg"
        if self.paint == b"S":
            operator = operator.upper()
        return b" ".join((color.operands(), operator, *self.geometry, b"re", self.paint))


def parse_appearance(data: bytes) -> AppearanceProgram:
    """Parse a canonical single-rectangle device-color appearance."""
    tokens = data.split(b" ")
    if data != b" ".join(tokens) or len(tokens) not in (8, 10):
        raise ValueError("appearance is not a single canonical rectangle paint")
    channels = len(tokens) - 7
    operator = tokens[channels]
    paint = tokens[-1]
    if (
        tokens[-2] != b"re"
        or paint not in (b"f", b"S")
        or operator
        != {
            (1, b"f"): b"g",
            (1, b"S"): b"G",
            (3, b"f"): b"rg",
            (3, b"S"): b"RG",
        }.get((channels, paint))
    ):
        raise ValueError("appearance has unsupported paint instructions")
    try:
        components = tuple(parse_number(item) for item in tokens[:channels])
        for item in tokens[channels + 1 : -2]:
            parse_number(item)
    except ValueError as error:
        raise ValueError("appearance has invalid numeric operands") from error
    if any(not 0 <= item <= 1 for item in components):
        raise ValueError("appearance color is outside [0, 1]")
    family: ColorFamily = "DeviceGray" if channels == 1 else "DeviceRGB"
    return AppearanceProgram(
        ColorValue(family, components), tuple(tokens[channels + 1 : -2]), paint
    )


def appearance_ref_roles(
    inventory: DocumentInventory,
) -> tuple[Mapping[ObjectRef, int], frozenset[ObjectRef]]:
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
    return use_counts, frozenset(protected)


def qualified_appearance(
    decoder: IndependentContentDecoder,
    annotation: AnnotationInventory,
    stream_ref: ObjectRef,
    use_counts: Mapping[ObjectRef, int],
    protected: frozenset[ObjectRef],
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
        or annotation.color_entries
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
    if use_counts[stream_ref] != 1 or stream_ref in protected:
        raise ValueError("appearance stream is shared with another use")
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
    use_counts, protected = appearance_ref_roles(inventory)
    revisions = []
    qualified = set()
    affected = []
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            for use in annotation.appearances:
                if isinstance(operation, Background) or not policy.selector.paths:
                    continue
                try:
                    program = qualified_appearance(
                        decoder, annotation, use.stream, use_counts, protected
                    )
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
