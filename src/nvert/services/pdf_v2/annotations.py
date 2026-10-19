from dataclasses import dataclass
from decimal import Decimal

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, IndirectObject, NumberObject

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue
from nvert.services.pdf_v2.operations import (
    Background,
    ColorOperation,
    PaintOperation,
    TransformPolicy,
)
from nvert.services.pdf_v2.readers import strict_pypdf_reader
from nvert.services.pdf_v2.types import (
    AnnotationInventory,
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
)

_RGB_CHANNELS = 3
_GRAY_CHANNELS = 1

_COLOR_ENTRIES = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
}


@dataclass(frozen=True, slots=True)
class AnnotationFailure:
    """Identify an annotation color that cannot be edited safely."""

    page_index: int
    ref: ObjectRef
    message: str


@dataclass(frozen=True, slots=True)
class AnnotationEdits:
    """Collect typed annotation color revisions and their page uses."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    failures: tuple[AnnotationFailure, ...]


def _color(value: object) -> ColorValue:
    if not isinstance(value, ArrayObject) or len(value) not in (_GRAY_CHANNELS, _RGB_CHANNELS):
        raise ValueError("annotation color must be a direct Gray or RGB array")
    result = []
    for item in value:
        if isinstance(item, IndirectObject) or not isinstance(item, (NumberObject, FloatObject)):
            raise ValueError("annotation color must contain direct numbers")
        component = Decimal(str(item))
        if not component.is_finite() or not 0 <= component <= 1:
            raise ValueError("annotation color component is outside [0, 1]")
        result.append(component)
    family: ColorFamily = "DeviceGray" if len(result) == _GRAY_CHANNELS else "DeviceRGB"
    return ColorValue(family, tuple(result))


def _dynamic_actions(node: DictionaryObject) -> bool:
    action = node.get("/A")
    return "/AA" in node or (
        isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript"
    )


def _revision(
    reader: PdfReader,
    annotation: AnnotationInventory,
    selected: tuple[str, ...],
    operation: PaintOperation,
) -> ObjectRevision | None:
    node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
    if not isinstance(node, DictionaryObject):
        raise ValueError("annotation is not a dictionary")
    if "/AP" in node:
        raise ValueError("annotation color has an appearance")
    if _dynamic_actions(node):
        raise ValueError("annotation has dynamic actions")
    entries = []
    for name in selected:
        current = _color(node.raw_get(name))
        target = operation.apply(current)
        if target != current:
            entries.append((name, b"[" + target.operands() + b"]"))
    return ObjectRevision(annotation.ref, tuple(entries)) if entries else None


def plan_annotations(
    source: bytes, inventory: DocumentInventory, operation: ColorOperation, policy: TransformPolicy
) -> AnnotationEdits:
    """Plan RGB color entries for static annotations without appearances."""
    if isinstance(operation, Background):
        return AnnotationEdits((), (), ())
    reader = strict_pypdf_reader(source, policy.inspection.password)
    revisions: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[AnnotationFailure] = []
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            selected = tuple(
                name
                for name, kind in _COLOR_ENTRIES.get(annotation.subtype or "", ())
                if name in annotation.color_entries and policy.selector.selects(kind)
            )
            if not selected:
                continue
            try:
                revision = _revision(reader, annotation, selected, operation)
            except ValueError as error:
                failures.append(AnnotationFailure(page_index, annotation.ref, str(error)))
                continue
            if revision is not None:
                revisions[annotation.ref] = revision
                affected.add(page_index)
    return AnnotationEdits(tuple(revisions.values()), tuple(sorted(affected)), tuple(failures))
