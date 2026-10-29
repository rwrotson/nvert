from dataclasses import dataclass
from decimal import Decimal

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NumberObject,
)

from nvert.services.pdf_v2.appearance_syntax import (
    empty_default_appearance,
    parse_default_appearance,
    regenerates_appearances,
)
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
from nvert.services.pdf_v2.writer import (
    _entry,
    _name_text,
    _object_entries,
    _open_source,
    _raw_entries_at,
    _SourceSnapshot,
)

_RGB_CHANNELS = 3
_GRAY_CHANNELS = 1
_PUSHBUTTON_FLAG = 1 << 16
_RADIO_FLAG = 1 << 15
_RICH_TEXT_FLAG = 1 << 25
_MAX_FIELD_DEPTH = 32

_COLOR_ENTRIES = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/FreeText": (("/DA", "text"),),
    "/Widget": (("/MK", "path_fill"), ("/DA", "text")),
}
# Typed colors that a recolored appearance stream of any other subtype accompanies.
_APPEARANCE_ENTRIES = (("/C", "path_stroke"), ("/IC", "path_fill"))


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
    if isinstance(action, IndirectObject):
        action = action.get_object()
    return "/AA" in node or (
        isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript"
    )


def _acroform(reader: PdfReader) -> DictionaryObject | None:
    root = reader.trailer["/Root"]
    form = root.get("/AcroForm") if isinstance(root, DictionaryObject) else None
    if isinstance(form, IndirectObject):
        form = form.get_object()
    return form if isinstance(form, DictionaryObject) else None


def _field_parent(node: DictionaryObject, ref: ObjectRef) -> tuple[ObjectRef, DictionaryObject]:
    parent_ref = node.raw_get("/Parent")
    if not isinstance(parent_ref, IndirectObject):
        raise ValueError("widget parent must be indirect")
    parent = parent_ref.get_object()
    if not isinstance(parent, DictionaryObject):
        raise ValueError("widget parent must be a field dictionary")
    if _dynamic_actions(parent):
        raise ValueError("widget parent has dynamic actions")
    kids = parent.get("/Kids")
    if not isinstance(kids, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (ref.number, ref.generation)
        for item in kids
    ):
        raise ValueError("widget is not registered in its parent field")
    return ObjectRef(parent_ref.idnum, parent_ref.generation), parent


def _field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    current, current_ref = node, ref
    seen = {ref}
    text_field = False
    for _ in range(_MAX_FIELD_DEPTH):
        field_type = current.get("/FT")
        if field_type not in (None, "/Tx"):
            raise ValueError("widget field tree must be text")
        text_field |= field_type == "/Tx"
        if "/Parent" not in current:
            if not text_field:
                raise ValueError("widget field tree has no text field type")
            return current_ref
        current_ref, parent = _field_parent(current, current_ref)
        if current_ref in seen:
            raise ValueError("widget field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise ValueError("widget field tree exceeds the supported depth")


def _any_field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if "/Parent" not in current:
            return current_ref
        current_ref, current = _field_parent(current, current_ref)
        if current_ref in seen:
            raise ValueError("widget field tree has a cycle")
        seen.add(current_ref)
    raise ValueError("widget field tree exceeds the supported depth")


def _widget_field(
    reader: PdfReader, node: DictionaryObject, ref: ObjectRef, *, appearance: bool
) -> None:
    """Qualify a widget's field tree; an appearance stream fixes how any field type looks."""
    root_ref = ref
    if appearance:
        root_ref = _any_field_root(node, ref)
    elif "/Parent" in node:
        if _inherited_field_type(node) == "/Btn":
            root_ref, root = _button_root(node, ref)
            _qualified_button(root, node)
        else:
            root_ref = _field_root(node, ref)
    elif node.get("/FT") not in ("/Tx", "/Btn"):
        raise ValueError("widget must be a merged text or button field")
    if not appearance and "/Parent" not in node and node.get("/FT") == "/Btn":
        _qualified_button(node, node)
    form = _acroform(reader)
    if form is None or "/XFA" in form or "/AA" in form or regenerates_appearances(form):
        raise ValueError("widget AcroForm is not qualified")
    fields = form.get("/Fields")
    if not isinstance(fields, ArrayObject) or not any(
        isinstance(item, IndirectObject)
        and (item.idnum, item.generation) == (root_ref.number, root_ref.generation)
        for item in fields
    ):
        raise ValueError("widget is not a root AcroForm field")


def _pushbutton_field(node: DictionaryObject) -> None:
    flags = node.raw_get("/Ff") if "/Ff" in node else None
    if (
        not isinstance(flags, NumberObject)
        or not int(flags) & _PUSHBUTTON_FLAG
        or int(flags) & _RADIO_FLAG
        or any(key in node for key in ("/V", "/DV", "/AS", "/DA"))
    ):
        raise ValueError("widget button is not a qualified pushbutton")


def _qualified_button(root: DictionaryObject, widget: DictionaryObject) -> None:
    flags = root.raw_get("/Ff") if "/Ff" in root else None
    if not isinstance(flags, NumberObject) or int(flags) < 0:
        raise ValueError("widget button flags are invalid")
    if int(flags) & _PUSHBUTTON_FLAG:
        _pushbutton_field(root)
        if widget is not root and any(key in widget for key in ("/V", "/DV", "/AS", "/DA")):
            raise ValueError("widget pushbutton has a field state")
        return
    value = root.raw_get("/V") if "/V" in root else None
    state = widget.raw_get("/AS") if "/AS" in widget else None
    if (
        not isinstance(value, NameObject)
        or not isinstance(state, NameObject)
        or ("/DV" in root and not isinstance(root.raw_get("/DV"), NameObject))
        or (widget is not root and any(key in widget for key in ("/V", "/DV", "/Ff", "/DA")))
    ):
        raise ValueError("widget button state is not qualified")
    if int(flags) & _RADIO_FLAG:
        if state not in ("/Off", value):
            raise ValueError("widget radio state differs from its field value")
    elif state != value:
        raise ValueError("widget checkbox state differs from its field value")


def _button_root(node: DictionaryObject, ref: ObjectRef) -> tuple[ObjectRef, DictionaryObject]:
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if current.get("/FT") not in (None, "/Btn") or "/DA" in current:
            raise ValueError("widget field tree is not a static button")
        if current is not node and any(key in current for key in ("/Subtype", "/AP")):
            raise ValueError("widget button parent is not a plain field")
        if "/Parent" not in current:
            if current.get("/FT") != "/Btn":
                raise ValueError("widget field tree has no button field type")
            return current_ref, current
        if "/Ff" in current or (
            current is not node and any(key in current for key in ("/V", "/DV", "/AS"))
        ):
            raise ValueError("widget button intermediate field has state or flags")
        current_ref, parent = _field_parent(current, current_ref)
        if current_ref in seen:
            raise ValueError("widget button field tree has a cycle")
        seen.add(current_ref)
        current = parent
    raise ValueError("widget button field tree exceeds the supported depth")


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


def _widget_replacements(mk: DictionaryObject, operation: PaintOperation) -> dict[str, bytes]:
    replacements: dict[str, bytes] = {}
    for name in ("/BC", "/BG"):
        if name not in mk:
            continue
        value = mk.raw_get(name)
        if isinstance(value, ArrayObject) and not value:
            continue
        current = _color(value)
        target = operation.apply(current)
        if target != current:
            replacements[name] = b"[" + target.operands() + b"]"
    return replacements


def _widget_mk(
    node: DictionaryObject,
    ref: ObjectRef,
    snapshot: _SourceSnapshot,
    operation: PaintOperation,
) -> bytes | None:
    mk = node.raw_get("/MK")
    if not isinstance(mk, DictionaryObject):
        raise ValueError("widget appearance characteristics must be a direct dictionary")
    raw = _entry(_object_entries(snapshot, ref), "/MK")
    if raw is None or not raw.startswith(b"<<"):
        raise ValueError("widget appearance characteristics are not direct")
    entries = _raw_entries_at(raw, 0)
    if len({_name_text(key) for key, _ in entries}) != len(entries):
        raise ValueError("widget appearance characteristics repeat an entry")
    replacements = _widget_replacements(mk, operation)
    if not replacements:
        return None
    return (
        b"<< "
        + b" ".join(key + b" " + replacements.get(_name_text(key), value) for key, value in entries)
        + b" >>"
    )


def _qualified_annotation(node: DictionaryObject, annotation: AnnotationInventory) -> None:
    if _dynamic_actions(node):
        raise ValueError("annotation has dynamic actions")
    if annotation.subtype == "/FreeText" and any(key in node for key in ("/RC", "/DS")):
        raise ValueError("rich text appearance is unsupported")


def _form_default_appearance(reader: PdfReader) -> object | None:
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


def _color_entries(annotation: AnnotationInventory) -> tuple[tuple[str, str], ...]:
    """Return the typed color entries to recolor and the paint kind that selects each."""
    entries = _COLOR_ENTRIES.get(annotation.subtype or "", ())
    if annotation.appearances and annotation.subtype != "/Widget":
        entries = tuple(dict.fromkeys((*entries, *_APPEARANCE_ENTRIES)))
    return entries


def _annotation_entries(
    reader: PdfReader, annotation: AnnotationInventory, policy: TransformPolicy
) -> tuple[str, ...]:
    selected = [
        name
        for name, kind in _color_entries(annotation)
        if name in annotation.color_entries and policy.selector.selects(kind)
    ]
    if (
        annotation.subtype == "/Widget"
        and "/DA" not in annotation.color_entries
        and policy.selector.text
    ):
        node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
        if (
            isinstance(node, DictionaryObject)
            and _inherited_field_type(node) != "/Btn"
            and _inherited_default_appearance(reader, node) is not None
        ):
            selected.append("/DA")
    return tuple(selected)


def _direct_colors(
    node: DictionaryObject,
    selected: tuple[str, ...],
    operation: PaintOperation,
    inherited_da: object | None,
) -> list[tuple[str, bytes]]:
    entries = []
    for name in selected:
        if name == "/MK":
            continue
        if name in ("/C", "/IC"):
            value = node.raw_get(name)
            if isinstance(value, ArrayObject) and not value:
                continue
        default = node.raw_get(name) if "/DA" in node else inherited_da
        if name == "/DA" and empty_default_appearance(default):
            continue
        appearance = parse_default_appearance(default) if name == "/DA" else None
        current = appearance.color if appearance is not None else _color(node.raw_get(name))
        target = operation.apply(current)
        if target != current:
            raw = (
                b"<" + appearance.render(target).hex().encode("ascii") + b">"
                if appearance is not None
                else b"[" + target.operands() + b"]"
            )
            entries.append((name, raw))
    return entries


def _revision(
    reader: PdfReader,
    annotation: AnnotationInventory,
    selected: tuple[str, ...],
    operation: PaintOperation,
    snapshot: _SourceSnapshot | None,
) -> ObjectRevision | None:
    node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
    if not isinstance(node, DictionaryObject):
        raise ValueError("annotation is not a dictionary")
    _qualified_annotation(node, annotation)
    if annotation.subtype == "/Widget":
        _widget_field(reader, node, annotation.ref, appearance=bool(annotation.appearances))
        if "/DA" in selected and _rich_text_field(node):
            raise ValueError("widget text uses rich text")
    entries: list[tuple[str, bytes]] = []
    if "/MK" in selected:
        if snapshot is None:
            raise ValueError("widget source snapshot is missing")
        revised_mk = _widget_mk(node, annotation.ref, snapshot, operation)
        if revised_mk is not None:
            reason = None if annotation.appearances else _viewer_drawn_color(node)
            if reason is not None:
                raise ValueError(reason)
            entries.append(("/MK", revised_mk))
    inherited_da = (
        _inherited_default_appearance(reader, node)
        if annotation.subtype == "/Widget" and "/DA" in selected and "/DA" not in node
        else None
    )
    entries.extend(_direct_colors(node, selected, operation, inherited_da))
    return ObjectRevision(annotation.ref, tuple(entries)) if entries else None


def _check_encrypted_strings(revision: ObjectRevision | None, *, encrypted: bool) -> None:
    # Raw entries keep their bytes, so a new string would miss the document's encryption.
    if encrypted and revision is not None and any(name == "/DA" for name, _ in revision.entries):
        raise ValueError("default appearance strings of an encrypted document are not rewritten")


def plan_annotations(
    source: bytes, inventory: DocumentInventory, operation: ColorOperation, policy: TransformPolicy
) -> AnnotationEdits:
    """Plan typed annotation colors, consistent with their interpreted appearance streams."""
    if isinstance(operation, Background):
        return AnnotationEdits((), (), ())
    reader = strict_pypdf_reader(source, policy.inspection.password)
    snapshot: _SourceSnapshot | None = None
    revisions: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[AnnotationFailure] = []
    for page_index in policy.pages or range(len(inventory.page_annotations)):
        page = inventory.page_annotations[page_index]
        for annotation in page.annotations:
            selected = _annotation_entries(reader, annotation, policy)
            if not selected:
                continue
            if "/MK" in selected and snapshot is None:
                snapshot = _open_source(source, inventory.input_sha256, policy.inspection)
            try:
                revision = _revision(reader, annotation, selected, operation, snapshot)
                _check_encrypted_strings(revision, encrypted=inventory.encrypted)
            except ValueError as error:
                failures.append(AnnotationFailure(page_index, annotation.ref, str(error)))
                continue
            if revision is not None:
                revisions[annotation.ref] = revision
                affected.add(page_index)
    return AnnotationEdits(tuple(revisions.values()), tuple(sorted(affected)), tuple(failures))
