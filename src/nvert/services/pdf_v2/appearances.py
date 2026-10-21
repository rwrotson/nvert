import hashlib
from dataclasses import dataclass

from pypdf.generic import DictionaryObject, IndirectObject, StreamObject

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, parse_number
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.operations import Background, ColorOperation, TransformPolicy
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef, ObjectRevision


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


def qualified_appearance(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    page_index: int,
    annotation_ref: ObjectRef,
    stream_ref: ObjectRef,
) -> AppearanceProgram:
    """Validate one static Link normal appearance and parse its paint."""
    annotation = next(
        item
        for item in inventory.page_annotations[page_index].annotations
        if item.ref == annotation_ref
    )
    if (
        annotation.subtype != "/Link"
        or annotation.appearance_entries != ("/N",)
        or annotation.appearance_state is not None
        or len(annotation.appearances) != 1
        or annotation.appearances[0].state is not None
        or annotation.color_entries
    ):
        raise ValueError("appearance is not a static Link normal stream")
    uses = sum(
        use.stream == stream_ref
        for page in inventory.page_annotations
        for item in page.annotations
        for use in item.appearances
    )
    if (
        uses != 1
        or any(stream_ref in contents.streams for contents in inventory.page_contents)
        or stream_ref in inventory.glyph_streams
        or any(
            binding.target == stream_ref
            for resources in inventory.page_resources
            for binding in resources.bindings
        )
        or any(
            binding.target == stream_ref
            for resources in inventory.resource_streams
            for binding in resources.bindings
        )
    ):
        raise ValueError("appearance stream is shared with another use")
    node = IndirectObject(
        annotation_ref.number, annotation_ref.generation, decoder.reader
    ).get_object()
    stream = IndirectObject(stream_ref.number, stream_ref.generation, decoder.reader).get_object()
    action = node.get("/A") if isinstance(node, DictionaryObject) else None
    if (
        not isinstance(node, DictionaryObject)
        or "/AA" in node
        or "/AS" in node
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
    revisions = []
    qualified = set()
    affected = []
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            for use in annotation.appearances:
                data = decoder.decode_stream(use.stream)
                if isinstance(operation, Background) or not policy.selector.paths:
                    continue
                try:
                    program = qualified_appearance(
                        decoder, inventory, page_index, annotation.ref, use.stream
                    )
                except ValueError:
                    continue
                qualified.add(use.stream)
                target = operation.apply(program.color)
                if target != program.color:
                    revisions.append(
                        ObjectRevision(
                            use.stream, (), hashlib.sha256(data).hexdigest(), program.render(target)
                        )
                    )
                    affected.append(page_index)
    return AppearanceEdits(tuple(revisions), frozenset(qualified), tuple(sorted(set(affected))))
