from decimal import Decimal

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NumberObject,
    PdfObject,
)

from nvert.services.pdf_v2.appearance_syntax import (
    AppearanceProgram,
    appearance_ref_roles,
    parse_appearance,
    parse_default_appearance,
    qualified_appearance,
)
from nvert.services.pdf_v2.colors import ColorFamily, ColorValue
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.operations import Background, PaintOperation
from nvert.services.pdf_v2.planner import TransformPlan
from nvert.services.pdf_v2.types import (
    AnnotationInventory,
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
)
from nvert.services.pdf_v2.verify_common import (
    PaintColor,
    expected_color,
    fail,
)

# Planned targets carry six decimal places; the verifier's exact targets differ by less.
_COMPONENT_TOLERANCE = Decimal("0.000001")
_PUSHBUTTON_FLAG = 1 << 16
_RADIO_FLAG = 1 << 15
_RICH_TEXT_FLAG = 1 << 25
_MAX_FIELD_DEPTH = 32
_RGB_CHANNELS = 3
_GRAY_CHANNELS = 1
_ANNOTATION_ENTRIES = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/FreeText": (("/DA", "text"),),
    "/Widget": (("/MK", "path_fill"), ("/DA", "text")),
}


def _annotation_color(value: object) -> ColorValue:
    if not isinstance(value, ArrayObject) or len(value) not in (_GRAY_CHANNELS, _RGB_CHANNELS):
        raise fail("annotation color is not a Gray or RGB array")
    components = []
    for item in value:
        if isinstance(item, IndirectObject) or not isinstance(item, (NumberObject, FloatObject)):
            raise fail("annotation color contains a nonnumeric component")
        component = Decimal(str(item))
        if not component.is_finite() or not 0 <= component <= 1:
            raise fail("annotation color component is outside [0, 1]")
        components.append(component)
    family: ColorFamily = "DeviceGray" if len(components) == _GRAY_CHANNELS else "DeviceRGB"
    return ColorValue(family, tuple(components))


def _expected_value(value: ColorValue, operation: PaintOperation) -> ColorValue:
    """Apply the verifier's own color model to a device annotation color."""
    target = expected_color(PaintColor(value.family, value.components), operation)
    family: ColorFamily = "DeviceGray" if target.family == "DeviceGray" else "DeviceRGB"
    return ColorValue(family, target.components)


def _same_value(actual: ColorValue, expected: ColorValue) -> bool:
    return actual.family == expected.family and all(
        abs(x - y) <= _COMPONENT_TOLERANCE
        for x, y in zip(actual.components, expected.components, strict=True)
    )


def _selected_annotation_entries(
    annotation: AnnotationInventory, plan: TransformPlan, reader: PdfReader
) -> tuple[str, ...]:
    selected = [
        name
        for name, kind in _ANNOTATION_ENTRIES.get(annotation.subtype or "", ())
        if name in annotation.color_entries and plan.selector.selects(kind)
    ]
    if (
        annotation.subtype == "/Widget"
        and "/DA" not in annotation.color_entries
        and plan.selector.text
    ):
        node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
        if (
            isinstance(node, DictionaryObject)
            and _inherited_field_type(node) != "/Btn"
            and _inherited_default_appearance(reader, node) is not None
        ):
            selected.append("/DA")
    return tuple(selected)


def _acroform(reader: PdfReader) -> DictionaryObject | None:
    root = reader.trailer["/Root"]
    form = root.get("/AcroForm") if isinstance(root, DictionaryObject) else None
    if isinstance(form, IndirectObject):
        form = form.get_object()
    return form if isinstance(form, DictionaryObject) else None


def _form_default_appearance(reader: PdfReader) -> PdfObject | None:
    form = _acroform(reader)
    return form.raw_get("/DA") if form is not None and "/DA" in form else None


def _inherited_default_appearance(reader: PdfReader, node: DictionaryObject) -> object | None:
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            break
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            break
        if "/DA" in parent:
            appearance: object = parent.raw_get("/DA")
            return appearance
        current = parent
    return _form_default_appearance(reader)


def _effective_default_appearance(reader: PdfReader, node: DictionaryObject) -> object:
    return node.raw_get("/DA") if "/DA" in node else _inherited_default_appearance(reader, node)


def _inherited_field_type(node: DictionaryObject) -> object | None:
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        if "/FT" in current:
            field_type: object = current.get("/FT")
            return field_type
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            break
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            break
        current = parent
    return None


def _transparent_annotation_color(
    before: DictionaryObject, after: DictionaryObject, name: str
) -> bool:
    original_color = before.raw_get(name)
    if not isinstance(original_color, ArrayObject) or original_color:
        return False
    updated_color = after.raw_get(name)
    if not isinstance(updated_color, ArrayObject) or updated_color:
        raise fail("transparent annotation color changed")
    return True


def _check_annotation_color(
    before: DictionaryObject,
    after: DictionaryObject,
    name: str,
    operation: PaintOperation,
    readers: tuple[PdfReader, PdfReader],
) -> bool:
    if name == "/MK":
        return _check_widget_colors(before.raw_get(name), after.raw_get(name), operation)
    if name in ("/C", "/IC") and _transparent_annotation_color(before, after, name):
        return False
    if name == "/DA":
        try:
            original = parse_default_appearance(_effective_default_appearance(readers[0], before))
            updated = parse_default_appearance(_effective_default_appearance(readers[1], after))
        except ValueError as error:
            raise fail("default appearance is unsupported") from error
        if (
            original.font_name != updated.font_name
            or original.font_size != updated.font_size
            or original.color_first != updated.color_first
        ):
            raise fail("default appearance changed its font or instruction order")
        source, actual = original.color, updated.color
    else:
        source = _annotation_color(before.raw_get(name))
        actual = _annotation_color(after.raw_get(name))
    if not _same_value(actual, _expected_value(source, operation)):
        raise fail("annotation color differs from the requested operation")
    return actual != source


def _check_widget_colors(source: PdfObject, target: PdfObject, operation: PaintOperation) -> bool:
    if not isinstance(source, DictionaryObject) or not isinstance(target, DictionaryObject):
        raise fail("widget appearance characteristics are not direct dictionaries")
    if set(source.keys()) != set(target.keys()):
        raise fail("widget appearance characteristics keys changed")
    changed = False
    for name in ("/BC", "/BG"):
        if name not in source:
            continue
        original, updated = source.raw_get(name), target.raw_get(name)
        if isinstance(original, ArrayObject) and not original:
            if not isinstance(updated, ArrayObject) or updated:
                raise fail("transparent widget color changed")
            continue
        before = _annotation_color(original)
        after = _annotation_color(updated)
        if not _same_value(after, _expected_value(before, operation)):
            raise fail("widget color differs from the requested operation")
        changed |= after != before
    return changed


def _check_field_parent(
    node: DictionaryObject, ref: ObjectRef
) -> tuple[ObjectRef, DictionaryObject]:
    parent_ref = node.raw_get("/Parent")
    if not isinstance(parent_ref, IndirectObject):
        raise fail("widget parent must be indirect")
    parent = parent_ref.get_object()
    if not isinstance(parent, DictionaryObject):
        raise fail("widget parent must be a field dictionary")
    if _annotation_has_dynamic_actions(parent):
        raise fail("widget parent has dynamic actions")
    kids = parent.get("/Kids")
    if not isinstance(kids, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (ref.number, ref.generation)
        for item in kids
    ):
        raise fail("widget is not registered in its parent field")
    return ObjectRef(parent_ref.idnum, parent_ref.generation), parent


def _check_field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    current, current_ref = node, ref
    seen = {ref}
    text_field = False
    for _ in range(_MAX_FIELD_DEPTH):
        field_type = current.get("/FT")
        if field_type not in (None, "/Tx"):
            raise fail("widget field tree must be text")
        text_field |= field_type == "/Tx"
        if "/Parent" not in current:
            if not text_field:
                raise fail("widget field tree has no text field type")
            return current_ref
        current_ref, parent = _check_field_parent(current, current_ref)
        if current_ref in seen:
            raise fail("widget field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise fail("widget field tree exceeds the supported depth")


def _check_widget_field(reader: PdfReader, node: DictionaryObject, ref: ObjectRef) -> None:
    root_ref = ref
    if "/Parent" in node:
        if _inherited_field_type(node) == "/Btn":
            root_ref, root = _check_button_root(node, ref)
            _check_qualified_button(root, node)
        else:
            root_ref = _check_field_root(node, ref)
    elif node.get("/FT") not in ("/Tx", "/Btn"):
        raise fail("widget is not a merged text or button field")
    if "/Parent" not in node and node.get("/FT") == "/Btn":
        _check_qualified_button(node, node)
    form = _acroform(reader)
    if form is None or any(key in form for key in ("/XFA", "/AA", "/NeedAppearances")):
        raise fail("widget AcroForm is not qualified")
    fields = form.get("/Fields")
    if not isinstance(fields, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (root_ref.number, root_ref.generation)
        for item in fields
    ):
        raise fail("widget is not a root AcroForm field")


def _check_pushbutton_field(node: DictionaryObject) -> None:
    flags = node.raw_get("/Ff") if "/Ff" in node else None
    if (
        not isinstance(flags, NumberObject)
        or not int(flags) & _PUSHBUTTON_FLAG
        or int(flags) & _RADIO_FLAG
        or any(key in node for key in ("/V", "/DV", "/AS", "/DA"))
    ):
        raise fail("widget button is not a qualified pushbutton")


def _check_qualified_button(root: DictionaryObject, widget: DictionaryObject) -> None:
    flags = root.raw_get("/Ff") if "/Ff" in root else None
    if not isinstance(flags, NumberObject) or int(flags) < 0:
        raise fail("widget button flags are invalid")
    if int(flags) & _PUSHBUTTON_FLAG:
        _check_pushbutton_field(root)
        if widget is not root and any(key in widget for key in ("/V", "/DV", "/AS", "/DA")):
            raise fail("widget pushbutton has a field state")
        return
    value = root.raw_get("/V") if "/V" in root else None
    state = widget.raw_get("/AS") if "/AS" in widget else None
    if (
        not isinstance(value, NameObject)
        or not isinstance(state, NameObject)
        or ("/DV" in root and not isinstance(root.raw_get("/DV"), NameObject))
        or (widget is not root and any(key in widget for key in ("/V", "/DV", "/Ff", "/DA")))
    ):
        raise fail("widget button state is not qualified")
    if int(flags) & _RADIO_FLAG:
        if state not in ("/Off", value):
            raise fail("widget radio state differs from its field value")
    elif state != value:
        raise fail("widget checkbox state differs from its field value")


def _check_button_root(
    node: DictionaryObject, ref: ObjectRef
) -> tuple[ObjectRef, DictionaryObject]:
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if current.get("/FT") not in (None, "/Btn") or "/DA" in current:
            raise fail("widget field tree is not a static button")
        if current is not node and any(key in current for key in ("/Subtype", "/AP")):
            raise fail("widget button parent is not a plain field")
        if "/Parent" not in current:
            if current.get("/FT") != "/Btn":
                raise fail("widget field tree has no button field type")
            return current_ref, current
        if "/Ff" in current or (
            current is not node and any(key in current for key in ("/V", "/DV", "/AS"))
        ):
            raise fail("widget button intermediate field has state or flags")
        current_ref, parent = _check_field_parent(current, current_ref)
        if current_ref in seen:
            raise fail("widget button field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise fail("widget button field tree exceeds the supported depth")


def _annotation_has_dynamic_actions(annotation: DictionaryObject) -> bool:
    action = annotation.get("/A")
    if isinstance(action, IndirectObject):
        action = action.get_object()
    return "/AA" in annotation or (
        isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript"
    )


def _expected_annotation_names(
    before: DictionaryObject,
    after: DictionaryObject,
    selected: tuple[str, ...],
    operation: PaintOperation,
    readers: tuple[PdfReader, PdfReader],
) -> set[str]:
    return {
        name
        for name in selected
        if _check_annotation_color(before, after, name, operation, readers)
    }


def _check_annotation_qualification(
    reader: PdfReader,
    annotation: AnnotationInventory,
    before: DictionaryObject,
) -> None:
    if "/AP" in before and annotation.subtype not in ("/Link", "/Square", "/Circle"):
        raise fail("selected annotation color has an appearance")
    if _annotation_has_dynamic_actions(before):
        raise fail("selected annotation color has dynamic actions")
    if annotation.subtype == "/FreeText" and any(key in before for key in ("/RC", "/DS")):
        raise fail("selected annotation uses rich text")
    if annotation.subtype == "/Widget":
        _check_widget_field(reader, before, annotation.ref)


def _inherited_flags(node: DictionaryObject) -> int:
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        flags = current.raw_get("/Ff") if "/Ff" in current else None
        if isinstance(flags, NumberObject):
            return int(flags)
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            break
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            break
        current = parent
    return 0


def _viewer_drawn_color(node: DictionaryObject) -> str | None:
    """Return why a viewer-drawn widget shows colors that /MK recoloring cannot invert."""
    style = node.get("/BS")
    if isinstance(style, DictionaryObject) and style.get("/S") in ("/B", "/I"):
        return "widget border shades derive from its colors"
    if _inherited_field_type(node) != "/Btn":
        return None
    # MuPDF bevels every pushbutton it draws without an appearance stream.
    if _inherited_flags(node) & _PUSHBUTTON_FLAG:
        return "widget border shades derive from its colors"
    # Without /DA, viewers draw the check or radio mark in their default color.
    return None if node.get("/AS") == "/Off" else "widget button mark keeps the viewer color"


def _rich_text_field(node: DictionaryObject) -> bool:
    """Report whether a field or its ancestors take text style from rich text."""
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        flags = current.raw_get("/Ff") if "/Ff" in current else None
        if any(key in current for key in ("/RV", "/DS")) or (
            isinstance(flags, NumberObject) and int(flags) & _RICH_TEXT_FLAG
        ):
            return True
        parent_ref = current.raw_get("/Parent") if "/Parent" in current else None
        if not isinstance(parent_ref, IndirectObject):
            return False
        parent = parent_ref.get_object()
        if not isinstance(parent, DictionaryObject):
            return False
        current = parent
    return True


def _check_annotation(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    annotation: AnnotationInventory,
    plan: TransformPlan,
    revised: dict[ObjectRef, ObjectRevision],
) -> bool:
    selected = _selected_annotation_entries(annotation, plan, decoders[0].reader)
    if not selected or isinstance(plan.operation, Background):
        return False
    before = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoders[0].reader
    ).get_object()
    after = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoders[1].reader
    ).get_object()
    if not isinstance(before, DictionaryObject) or not isinstance(after, DictionaryObject):
        raise fail("annotation is not a dictionary")
    _check_annotation_qualification(decoders[0].reader, annotation, before)
    if annotation.subtype == "/Widget" and "/DA" in selected and _rich_text_field(before):
        raise fail("selected widget text uses rich text")
    expected_names = _expected_annotation_names(
        before, after, selected, plan.operation, (decoders[0].reader, decoders[1].reader)
    )
    if not expected_names:
        return False
    reason = _viewer_drawn_color(before) if "/MK" in expected_names else None
    if reason is not None:
        raise fail(reason)
    revision = revised.get(annotation.ref)
    if revision is None or {name for name, _ in revision.entries} != expected_names:
        raise fail("annotation color revision is missing or has extra entries")
    return True


def check_annotation_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
) -> tuple[set[ObjectRef], set[int]]:
    """Check typed annotation color revisions; return revised refs and affected pages."""
    revised = {item.ref: item for item in plan.object_revisions}
    changed: set[ObjectRef] = set()
    affected: set[int] = set()
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            if page_index not in plan.selected_pages:
                if annotation.ref in revised:
                    raise fail("unselected page annotation was revised")
                continue
            if _check_annotation(decoders, annotation, plan, revised):
                changed.add(annotation.ref)
                affected.add(page_index)
    return changed, affected


def _check_appearance_program(
    program: AppearanceProgram, revised: bytes, targets: tuple[ColorValue, ...]
) -> None:
    """Require the same paths and paints with each paint's expected color."""
    try:
        updated = parse_appearance(revised)
    except ValueError as error:
        raise fail("annotation appearance color differs from operation") from error
    if (
        updated.wrapped != program.wrapped
        or len(updated.paints) != len(program.paints)
        or any(
            after.geometry != before.geometry
            or after.paint != before.paint
            or not _same_value(after.color, target)
            for before, after, target in zip(program.paints, updated.paints, targets, strict=True)
        )
    ):
        raise fail("annotation appearance color differs from operation")


def _check_unselected_appearances(
    inventory: DocumentInventory, plan: TransformPlan, revised: dict[ObjectRef, ObjectRevision]
) -> None:
    for page_index, page in enumerate(inventory.page_annotations):
        if page_index in plan.selected_pages:
            continue
        if any(
            use.stream in revised
            for annotation in page.annotations
            for use in annotation.appearances
        ):
            raise fail("unselected page appearance was revised")


def check_appearance_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
) -> tuple[set[ObjectRef], set[int]]:
    """Check that every qualified appearance stream carries its expected colors."""
    revised = {item.ref: item for item in plan.object_revisions}
    changed: set[ObjectRef] = set()
    affected: set[int] = set()
    if isinstance(plan.operation, Background) or not plan.selector.paths:
        return changed, affected
    roles = appearance_ref_roles(inventory)
    _check_unselected_appearances(inventory, plan, revised)
    for page_index in plan.selected_pages:
        page = inventory.page_annotations[page_index]
        for annotation in page.annotations:
            for use in annotation.appearances:
                try:
                    program = qualified_appearance(decoders[0], annotation, use.stream, roles)
                except ValueError:
                    continue
                targets = tuple(
                    _expected_value(paint.color, plan.operation) for paint in program.paints
                )
                revision = revised.get(use.stream)
                if revision is None and all(
                    _same_value(paint.color, target)
                    for paint, target in zip(program.paints, targets, strict=True)
                ):
                    continue
                if (
                    revision is None
                    or revision.entries
                    or decoders[1].decode_stream(use.stream) != revision.decoded
                ):
                    raise fail("annotation appearance color differs from operation")
                _check_appearance_program(program, revision.decoded, targets)
                changed.add(use.stream)
                affected.add(page_index)
    return changed, affected
