from collections.abc import Mapping
from decimal import Decimal
from typing import Final

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
)

from nvert.services.pdf.action_syntax import document_failure, trigger_failure
from nvert.services.pdf.appearance_syntax import (
    DefaultAppearance,
    empty_default_appearance,
    has_rich_text,
    invisible_annotation,
    parse_default_appearance,
    regenerates_appearances,
)
from nvert.services.pdf.colors import RGB8, ColorFamily, ColorValue
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.entries import resolved_get, unresolved_get
from nvert.services.pdf.operations import Background, PaintOperation
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.rich_text_syntax import (
    RichText,
    encode_text,
    hex_color,
    parse_default_style,
    parse_rich_text,
)
from nvert.services.pdf.types import (
    AnnotationInventory,
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
)
from nvert.services.pdf.verify_common import (
    PaintColor,
    expected_color,
    fail,
)

# Planned targets carry six decimal places; the verifier's exact targets differ by less.
_COMPONENT_TOLERANCE: Final[Decimal] = Decimal("0.000001")
_PUSHBUTTON_FLAG: Final[int] = 1 << 16
_RADIO_FLAG: Final[int] = 1 << 15
_RICH_TEXT_FLAG: Final[int] = 1 << 25
_MAX_FIELD_DEPTH: Final[int] = 32
_TEXT_FIELDS: Final[tuple[str, ...]] = ("/Tx", "/Ch")
_BLACK: Final[RGB8] = (0, 0, 0)
# The verifier's 8-bit targets may differ from planned ones by rounding.
_RGB8_TOLERANCE: Final[int] = 1
_RGB_CHANNELS: Final[int] = 3
_GRAY_CHANNELS: Final[int] = 1
_ANNOTATION_ENTRIES: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/FreeText": (("/DA", "text"),),
    "/Widget": (("/MK", "path_fill"), ("/DA", "text")),
}
_APPEARANCE_ENTRIES: Final[tuple[tuple[str, str], ...]] = (
    ("/C", "path_stroke"),
    ("/IC", "path_fill"),
)


def _annotation_color(value: object) -> ColorValue:
    if isinstance(value, IndirectObject):
        value = value.get_object()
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
    entries = _ANNOTATION_ENTRIES.get(annotation.subtype or "", ())
    if annotation.appearances and annotation.subtype != "/Widget":
        entries = tuple(dict.fromkeys((*entries, *_APPEARANCE_ENTRIES)))
    selected = [
        name
        for name, kind in entries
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
            # A viewer draws a button mark without an appearance in the default appearance color.
            and (
                _inherited_field_type(node) != "/Btn"
                or not annotation.appearances
                or _form_regenerates(reader)
            )
            and _inherited_default_appearance(reader, node) is not None
        ):
            selected.append("/DA")
    return tuple(selected)


def _form_regenerates(reader: PdfReader) -> bool:
    form = _acroform(reader)
    return form is not None and regenerates_appearances(form)


def _acroform(reader: PdfReader) -> DictionaryObject | None:
    root = reader.trailer["/Root"]
    form = resolved_get(root, "/AcroForm") if isinstance(root, DictionaryObject) else None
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
            field_type: object = resolved_get(current, "/FT")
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


def _parsed_appearances(
    source: object, target: object
) -> tuple[DefaultAppearance, DefaultAppearance] | None:
    """Parse both default appearances, or return None when an empty one stays unchanged."""
    try:
        if empty_default_appearance(source):
            if target != source:
                raise fail("an empty default appearance changed")
            return None
        return parse_default_appearance(source), parse_default_appearance(target)
    except ValueError as error:
        raise fail("default appearance is unsupported") from error


def _appearance_pairs(
    original: DefaultAppearance, updated: DefaultAppearance, operation: PaintOperation
) -> list[tuple[ColorValue, ColorValue]]:
    """Pair original and updated colors, including a fill added after the instructions."""
    shape, revised = original.shape(), updated.shape()
    added = len(revised) - len(shape)
    if revised[: len(shape)] != shape or added not in (0, 1):
        raise fail("default appearance changed its instructions")
    pairs = [
        (before, after)
        for (_, _, before), (_, _, after) in zip(original.colors, updated.colors, strict=False)
    ]
    if added:
        index, stroke, color = updated.colors[-1]
        if original.explicit_fill or stroke or index != len(revised) - 1:
            raise fail("default appearance added an unexpected instruction")
        pairs.append((original.fill, color))
    elif not original.explicit_fill and _expected_value(original.fill, operation) != original.fill:
        raise fail("default appearance keeps the initial black")
    return pairs


def _check_default_appearance(source: object, target: object, operation: PaintOperation) -> bool:
    """Check a default appearance's mapped colors and unchanged instructions; report a change."""
    parsed = _parsed_appearances(source, target)
    if parsed is None:
        return False
    original, updated = parsed
    pairs = _appearance_pairs(original, updated, operation)
    for before, after in pairs:
        if not _same_value(after, _expected_value(before, operation)):
            raise fail("annotation color differs from the requested operation")
    return len(updated.instructions) != len(original.instructions) or any(
        before != after for before, after in pairs
    )


def _expected_rgb(rgb: RGB8, operation: PaintOperation) -> RGB8:
    target = _expected_value(ColorValue.from_rgb8(rgb, "DeviceRGB"), operation)
    return target.srgb8()


def _close_rgb(actual: RGB8, expected: RGB8) -> bool:
    return all(abs(x - y) <= _RGB8_TOLERANCE for x, y in zip(actual, expected, strict=True))


def _check_rich_colors(before: RichText, after: RichText, operation: PaintOperation) -> bool:
    """Check that rich text changes only its color values, as the operation maps them."""
    expected = tuple(_expected_rgb(color.rgb, operation) for color in before.colors)
    actual = tuple(color.rgb for color in after.colors)
    if len(actual) != len(expected) or before.render(actual) != after.render(actual):
        raise fail("rich text changed outside its colors")
    if not all(_close_rgb(x, y) for x, y in zip(actual, expected, strict=True)):
        raise fail("rich text color differs from the requested operation")
    return actual != tuple(color.rgb for color in before.colors)


def _parse_rich(value: object, *, markup: bool) -> RichText:
    try:
        return parse_rich_text(value) if markup else parse_default_style(value)
    except ValueError as error:
        raise fail("rich text is unsupported") from error


def _check_added_style(before: DictionaryObject, after: DictionaryObject, black: RGB8) -> None:
    """Check a default style that gained the mapped initial black as its last declaration."""
    style = _parse_rich(after["/DS"], markup=False)
    if not style.colors or not _close_rgb(style.colors[-1].rgb, black):
        raise fail("added default style color differs from the requested operation")
    added = style.colors[-1].rgb
    expected = (
        _parse_rich(before["/DS"], markup=False).with_default(added)
        if "/DS" in before
        else encode_text(f"color:{hex_color(added)}", "pdfdoc")
    )
    if style.render(tuple(color.rgb for color in style.colors)) != expected:
        raise fail("default style changed outside its added color")


def _check_rich_entry(
    before: DictionaryObject,
    after: DictionaryObject,
    name: str,
    operation: PaintOperation,
) -> bool:
    if name not in after:
        raise fail("rich text entry disappeared")
    markup = name != "/DS"
    return _check_rich_colors(
        _parse_rich(before[name], markup=markup), _parse_rich(after[name], markup=markup), operation
    )


def _check_rich_text(
    before: DictionaryObject, after: DictionaryObject, markup: str, operation: PaintOperation
) -> set[str]:
    """Check recolored /DS and /RC or /RV; return the names that changed."""
    changed = (
        {markup}
        if markup in before and _check_rich_entry(before, after, markup, operation)
        else set()
    )
    style = _parse_rich(before["/DS"], markup=False) if "/DS" in before else None
    black = _expected_rgb(_BLACK, operation)
    if (
        (markup in before or style is not None)
        and (style is None or not style.colors)
        and black != _BLACK
    ):
        if "/DS" not in after:
            raise fail("rich text default color was not added")
        _check_added_style(before, after, black)
        changed.add("/DS")
    elif style is not None:
        if _check_rich_entry(before, after, "/DS", operation):
            changed.add("/DS")
    elif "/DS" in after:
        raise fail("default style was added without a need")
    return changed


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
        return _check_default_appearance(
            _effective_default_appearance(readers[0], before),
            _effective_default_appearance(readers[1], after),
            operation,
        )
    source = _annotation_color(before.raw_get(name))
    actual = _annotation_color(after.raw_get(name))
    if not _same_value(actual, _expected_value(source, operation)):
        raise fail("annotation color differs from the requested operation")
    return actual != source


def _resolved(value: PdfObject) -> PdfObject:
    return (value.get_object() or value) if isinstance(value, IndirectObject) else value


def _check_widget_colors(source: PdfObject, target: PdfObject, operation: PaintOperation) -> bool:
    source, target = _resolved(source), _resolved(target)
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
    failure = trigger_failure(parent)
    if failure is not None:
        raise fail(f"widget parent: {failure}")
    kids = resolved_get(parent, "/Kids")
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
        field_type = resolved_get(current, "/FT")
        if field_type not in (None, *_TEXT_FIELDS):
            raise fail("widget field tree must be text or choice")
        text_field |= field_type in _TEXT_FIELDS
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


def _field_tree_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef | None:
    """Return a widget's root field, or None when no field tree registers the widget."""
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if "/Parent" not in current:
            return current_ref
        parent_ref = current.raw_get("/Parent")
        parent = parent_ref.get_object() if isinstance(parent_ref, IndirectObject) else None
        kids = resolved_get(parent, "/Kids") if isinstance(parent, DictionaryObject) else None
        if not isinstance(kids, ArrayObject) or not _listed(kids, current_ref):
            return None
        current_ref, current = _check_field_parent(current, current_ref)
        if current_ref in seen:
            raise fail("widget field tree has a cycle")
        seen.add(current_ref)
    raise fail("widget field tree exceeds the supported depth")


def _listed(items: ArrayObject, ref: ObjectRef) -> bool:
    return any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (ref.number, ref.generation)
        for item in items
    )


def _naming_parents(node: DictionaryObject) -> bool:
    """Report whether every ancestor of a field only contributes a partial field name."""
    current = node
    for _ in range(_MAX_FIELD_DEPTH):
        parent = unresolved_get(current, "/Parent")
        parent = parent.get_object() if isinstance(parent, IndirectObject) else None
        if not isinstance(parent, DictionaryObject):
            return True
        if any(key in parent for key in ("/FT", "/V", "/DV", "/Ff", "/DA", "/AP")):
            return False
        current = parent
    return False


def _check_named_field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    """Qualify a terminal field whose ancestors only contribute partial field names."""
    if resolved_get(node, "/FT") not in (*_TEXT_FIELDS, "/Btn"):
        raise fail("widget must be a merged text, choice, or button field")
    if resolved_get(node, "/FT") == "/Btn":
        _check_qualified_button(node, node)
    root = _field_tree_root(node, ref)
    if root is None:
        raise fail("widget is not registered in its parent field")
    return root


def _check_drawn_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    if "/Parent" in node and "/FT" in node and "/T" in node and _naming_parents(node):
        return _check_named_field_root(node, ref)
    if "/Parent" in node:
        if _inherited_field_type(node) == "/Btn":
            root_ref, root = _check_button_root(node, ref)
            _check_qualified_button(root, node)
            return root_ref
        return _check_field_root(node, ref)
    if resolved_get(node, "/FT") not in (*_TEXT_FIELDS, "/Btn", "/Sig"):
        raise fail("widget is not a merged text, choice, button, or signature field")
    if resolved_get(node, "/FT") == "/Btn":
        _check_qualified_button(node, node)
    return ref


def _check_widget_field(
    reader: PdfReader, node: DictionaryObject, ref: ObjectRef, *, appearance: bool
) -> bool:
    """Qualify a widget's field tree; return whether viewers may regenerate its appearance."""
    form = _acroform(reader)
    fields = resolved_get(form, "/Fields") if form is not None else None
    if appearance:
        root_ref = _field_tree_root(node, ref)
        if (
            form is None
            or root_ref is None
            or not isinstance(fields, ArrayObject)
            or not _listed(fields, root_ref)
        ):
            return False
    else:
        root_ref = _check_drawn_root(node, ref)
        if form is None:
            raise fail("widget AcroForm is not qualified")
        if not isinstance(fields, ArrayObject) or not _listed(fields, root_ref):
            raise fail("widget is not a root AcroForm field")
    failure = trigger_failure(form)
    if failure is not None:
        raise fail(f"widget AcroForm: {failure}")
    return regenerates_appearances(form)


def _check_pushbutton_field(node: DictionaryObject) -> None:
    flags = node.raw_get("/Ff") if "/Ff" in node else None
    if (
        not isinstance(flags, NumberObject)
        or not int(flags) & _PUSHBUTTON_FLAG
        or int(flags) & _RADIO_FLAG
        or any(key in node for key in ("/V", "/DV", "/AS"))
    ):
        raise fail("widget button is not a qualified pushbutton")


def _check_qualified_button(root: DictionaryObject, widget: DictionaryObject) -> None:
    # A field without /Ff has no flags set.
    flags = root.raw_get("/Ff") if "/Ff" in root else NumberObject(0)
    if not isinstance(flags, NumberObject) or int(flags) < 0:
        raise fail("widget button flags are invalid")
    if int(flags) & _PUSHBUTTON_FLAG:
        _check_pushbutton_field(root)
        if widget is not root and any(key in widget for key in ("/V", "/DV", "/AS")):
            raise fail("widget pushbutton has a field state")
        return
    value = root.raw_get("/V") if "/V" in root else None
    state = widget.raw_get("/AS") if "/AS" in widget else None
    if (
        not isinstance(value, NameObject)
        or not isinstance(state, NameObject)
        or ("/DV" in root and not isinstance(root.raw_get("/DV"), NameObject))
        or (widget is not root and any(key in widget for key in ("/V", "/DV", "/Ff")))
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
        if resolved_get(current, "/FT") not in (None, "/Btn"):
            raise fail("widget field tree is not a static button")
        if current is not node and any(key in current for key in ("/Subtype", "/AP")):
            raise fail("widget button parent is not a plain field")
        if "/Parent" not in current:
            if resolved_get(current, "/FT") != "/Btn":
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


def _check_annotation_qualification(before: DictionaryObject) -> None:
    failure = trigger_failure(before)
    if failure is not None:
        raise fail(f"selected annotation action: {failure}")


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


def _viewer_drawn_color(node: DictionaryObject, *, marked: bool) -> str | None:
    """Return why a viewer-drawn widget shows colors that /MK recoloring cannot invert."""
    style = resolved_get(node, "/BS")
    if isinstance(style, DictionaryObject) and resolved_get(style, "/S") in ("/B", "/I"):
        return "widget border shades derive from its colors"
    if _inherited_field_type(node) != "/Btn":
        return None
    # MuPDF bevels every pushbutton it draws without an appearance stream.
    if _inherited_flags(node) & _PUSHBUTTON_FLAG:
        return "widget border shades derive from its colors"
    # Without /DA, viewers draw the check or radio mark in their default color.
    if marked or resolved_get(node, "/AS") == "/Off":
        return None
    return "widget button mark keeps the viewer color"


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


def _widget_selection(
    reader: PdfReader,
    annotation: AnnotationInventory,
    before: DictionaryObject,
    selected: tuple[str, ...],
    plan: TransformPlan,
) -> tuple[tuple[str, ...], bool]:
    """Qualify a widget; return its selected entries and whether viewers draw its colors."""
    regenerated = _check_widget_field(
        reader, before, annotation.ref, appearance=bool(annotation.appearances)
    )
    if (
        regenerated
        and plan.selector.text
        and "/DA" not in selected
        and _inherited_default_appearance(reader, before) is not None
    ):
        selected = (*selected, "/DA")
    return selected, regenerated or not annotation.appearances


def _check_widget_rich_text(
    before: DictionaryObject, after: DictionaryObject, operation: PaintOperation
) -> set[str]:
    if not _rich_text_field(before):
        return set()
    if "/Parent" in before and not any(key in before for key in ("/RV", "/DS")):
        raise fail("selected widget text uses inherited rich text")
    return _check_rich_text(before, after, "/RV", operation)


def _subtype_checks(
    context: tuple[PdfReader, AnnotationInventory, TransformPlan],
    nodes: tuple[DictionaryObject, DictionaryObject],
    selected: tuple[str, ...],
) -> tuple[tuple[str, ...], bool, set[str]]:
    """Check widget and FreeText specifics; return entries, viewer drawing, and rich text."""
    reader, annotation, plan = context
    before, after = nodes
    operation = plan.operation
    if isinstance(operation, Background):
        return selected, False, set()
    if annotation.subtype == "/Widget":
        selected, drawn = _widget_selection(reader, annotation, before, selected, plan)
        static = bool(annotation.appearances) and _field_tree_root(before, annotation.ref) is None
        rich = (
            _check_widget_rich_text(before, after, operation)
            if "/DA" in selected and not static
            else set()
        )
        return selected, drawn, rich
    if annotation.subtype == "/FreeText" and plan.selector.text:
        return selected, False, _check_rich_text(before, after, "/RC", operation)
    return selected, False, set()


def _check_annotation(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    annotation: AnnotationInventory,
    plan: TransformPlan,
    revised: dict[ObjectRef, ObjectRevision],
) -> bool:
    if isinstance(plan.operation, Background):
        return False
    reader = decoders[0].reader
    selected = _selected_annotation_entries(annotation, plan, reader)
    before = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
    if not selected and not (
        isinstance(before, DictionaryObject) and has_rich_text(before, annotation.subtype)
    ):
        return False
    after = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoders[1].reader
    ).get_object()
    if not isinstance(before, DictionaryObject) or not isinstance(after, DictionaryObject):
        raise fail("annotation is not a dictionary")
    _check_annotation_qualification(before)
    selected, drawn, rich = _subtype_checks((reader, annotation, plan), (before, after), selected)
    expected_names = rich | _expected_annotation_names(
        before, after, selected, plan.operation, (reader, decoders[1].reader)
    )
    if not expected_names:
        return False
    reason = (
        _viewer_drawn_color(before, marked="/DA" in selected)
        if "/MK" in expected_names and drawn
        else None
    )
    if reason is not None:
        raise fail(reason)
    revision = revised.get(annotation.ref)
    if revision is None or {name for name, _ in revision.entries} != expected_names:
        raise fail("annotation color revision is missing or has extra entries")
    return True


def _form_dictionaries(
    readers: tuple[PdfReader, PdfReader],
) -> tuple[DictionaryObject, DictionaryObject, ObjectRef] | None:
    """Return the AcroForm before and after, and the object that holds it."""
    roots = [reader.trailer["/Root"] for reader in readers]
    raw = (
        roots[0].raw_get("/AcroForm")
        if isinstance(roots[0], DictionaryObject) and "/AcroForm" in roots[0]
        else None
    )
    root_ref = readers[0].trailer.raw_get("/Root")
    if isinstance(raw, IndirectObject):
        holder = ObjectRef(raw.idnum, raw.generation)
    elif isinstance(root_ref, IndirectObject):
        holder = ObjectRef(root_ref.idnum, root_ref.generation)
    else:
        return None
    forms = [_acroform(reader) for reader in readers]
    if forms[0] is None or forms[1] is None:
        return None
    return forms[0], forms[1], holder


def _same_raw(first: object, second: object) -> bool:
    """Compare two parsed values, references by number, without following them."""
    if isinstance(first, IndirectObject) or isinstance(second, IndirectObject):
        return (
            isinstance(first, IndirectObject)
            and isinstance(second, IndirectObject)
            and (first.idnum, first.generation) == (second.idnum, second.generation)
        )
    if isinstance(first, ArrayObject) and isinstance(second, ArrayObject):
        return len(first) == len(second) and all(
            _same_raw(x, y) for x, y in zip(first, second, strict=True)
        )
    if isinstance(first, DictionaryObject) and isinstance(second, DictionaryObject):
        return set(first) == set(second) and all(
            _same_raw(first.raw_get(key), second.raw_get(key)) for key in first
        )
    return type(first) is type(second) and first == second


def _keeps_xfa(form: DictionaryObject) -> bool:
    return "/XFA" in form and not isinstance(resolved_get(form, "/XFA"), NullObject)


def _check_form_revision(
    readers: tuple[PdfReader, PdfReader],
    revised: dict[ObjectRef, ObjectRevision],
    plan: TransformPlan,
    page_count: int,
) -> ObjectRef | None:
    """Check that a changed document drops a static XFA form and keeps its AcroForm."""
    found = _form_dictionaries(readers)
    if found is None:
        return None
    before, after, holder = found
    fields = resolved_get(before, "/Fields")
    static = _keeps_xfa(before) and isinstance(fields, ArrayObject) and bool(fields)
    if holder not in revised:
        if static and not plan.unchanged:
            raise fail("a changed document keeps its XFA form")
        return None
    if not static:
        raise fail("form revision removes no static XFA form")
    if _keeps_xfa(after):
        raise fail("revised AcroForm keeps its XFA form")
    if plan.selected_pages != tuple(range(page_count)):
        raise fail("XFA removal requires all pages")
    if set(before) - {"/XFA"} != set(after) - {"/XFA"} or any(
        not _same_raw(before.raw_get(key), after.raw_get(key)) for key in before if key != "/XFA"
    ):
        raise fail("revised AcroForm changed outside its XFA form")
    return holder


def _check_document_scripts(
    reader: PdfReader, inventory: DocumentInventory, plan: TransformPlan
) -> None:
    if not any(
        annotation.subtype == "/Widget"
        for index in plan.selected_pages
        for annotation in inventory.page_annotations[index].annotations
    ):
        return
    root = reader.trailer["/Root"]
    if not isinstance(root, DictionaryObject):
        raise fail("document catalog is not a dictionary")
    pages = [page for page in reader.pages if isinstance(page, DictionaryObject)]
    failure = document_failure(root, pages)
    if failure is not None:
        raise fail(f"document script: {failure}")


def check_annotation_revisions(
    decoders: tuple[IndependentContentDecoder, IndependentContentDecoder],
    inventory: DocumentInventory,
    plan: TransformPlan,
) -> tuple[set[ObjectRef], set[int]]:
    """Check typed annotation color revisions; return revised refs and affected pages."""
    revised = {item.ref: item for item in plan.object_revisions}
    changed: set[ObjectRef] = set()
    affected: set[int] = set()
    if not isinstance(plan.operation, Background):
        _check_document_scripts(decoders[0].reader, inventory, plan)
    for page_index, page in enumerate(inventory.page_annotations):
        for annotation in page.annotations:
            node = IndirectObject(
                annotation.ref.number, annotation.ref.generation, decoders[0].reader
            ).get_object()
            hidden = isinstance(node, DictionaryObject) and invisible_annotation(node)
            if page_index not in plan.selected_pages or hidden:
                if annotation.ref in revised:
                    raise fail("an unselected or invisible annotation was revised")
                continue
            if _check_annotation(decoders, annotation, plan, revised):
                changed.add(annotation.ref)
                affected.add(page_index)
    form = _check_form_revision(
        (decoders[0].reader, decoders[1].reader), revised, plan, inventory.page_count
    )
    if form is not None:
        changed.add(form)
    return changed, affected
