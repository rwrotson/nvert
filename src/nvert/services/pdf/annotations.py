from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, final

from pypdf import PdfReader
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
)

from nvert.services.pdf.action_syntax import document_failure, trigger_failure
from nvert.services.pdf.appearance_syntax import (
    empty_default_appearance,
    has_rich_text,
    invisible_annotation,
    parse_default_appearance,
    regenerates_appearances,
)
from nvert.services.pdf.colors import RGB8, ColorFamily, ColorValue
from nvert.services.pdf.entries import resolved_get, unresolved_get
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    PaintOperation,
    TransformPolicy,
)
from nvert.services.pdf.readers import strict_pypdf_reader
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
from nvert.services.pdf.writer import (
    _entry,
    _name_text,
    _object_entries,
    _open_source,
    _raw_dict,
    _raw_entries_at,
    _referenced_value,
    _SourceSnapshot,
)

_RGB_CHANNELS: Final[int] = 3
_GRAY_CHANNELS: Final[int] = 1
_PUSHBUTTON_FLAG: Final[int] = 1 << 16
_RADIO_FLAG: Final[int] = 1 << 15
_RICH_TEXT_FLAG: Final[int] = 1 << 25
_MAX_FIELD_DEPTH: Final[int] = 32
# Field types whose viewer-drawn value uses the default appearance and /MK colors.
_TEXT_FIELDS: Final[tuple[str, ...]] = ("/Tx", "/Ch")
_BLACK: Final[RGB8] = (0, 0, 0)

_COLOR_ENTRIES: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    "/Link": (("/C", "path_stroke"),),
    "/Square": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/Circle": (("/C", "path_stroke"), ("/IC", "path_fill")),
    "/FreeText": (("/DA", "text"),),
    "/Widget": (("/MK", "path_fill"), ("/DA", "text")),
}
# Typed colors that a recolored appearance stream of any other subtype accompanies.
_APPEARANCE_ENTRIES: Final[tuple[tuple[str, str], ...]] = (
    ("/C", "path_stroke"),
    ("/IC", "path_fill"),
)


@final
@dataclass(slots=True)
class _Source:
    """Open the raw source snapshot only when a revision needs raw entries."""

    source: bytes
    sha256: str
    policy: TransformPolicy
    snapshot: _SourceSnapshot | None = None

    def get(self) -> _SourceSnapshot:
        """Return the snapshot, opening it on first use."""
        if self.snapshot is None:
            self.snapshot = _open_source(self.source, self.sha256, self.policy.inspection)
        return self.snapshot


@dataclass(frozen=True, slots=True)
class AnnotationFailure:
    """Identify an annotation color that cannot be edited safely."""

    page_index: int | None
    ref: ObjectRef | None
    message: str


@dataclass(frozen=True, slots=True)
class AnnotationEdits:
    """Collect typed annotation color revisions, their page uses, and an XFA removal."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    failures: tuple[AnnotationFailure, ...]
    # Removes /XFA so viewers show the recolored AcroForm; applied only with other edits.
    form: ObjectRevision | None = None


def _color(value: object) -> ColorValue:
    # A revision writes a direct array, so an indirect one stays for any other user.
    if isinstance(value, IndirectObject):
        value = value.get_object()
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


def _form_regenerates(reader: PdfReader) -> bool:
    form = _acroform(reader)
    return form is not None and regenerates_appearances(form)


def _acroform(reader: PdfReader) -> DictionaryObject | None:
    root = reader.trailer["/Root"]
    form = resolved_get(root, "/AcroForm") if isinstance(root, DictionaryObject) else None
    if isinstance(form, IndirectObject):
        form = form.get_object()
    return form if isinstance(form, DictionaryObject) else None


def has_static_xfa(reader: PdfReader) -> bool:
    """Report a live XFA entry backed by AcroForm fields."""
    form = _acroform(reader)
    if form is None or "/XFA" not in form or isinstance(resolved_get(form, "/XFA"), NullObject):
        return False
    fields = resolved_get(form, "/Fields")
    return isinstance(fields, ArrayObject) and bool(fields)


def _field_parent(node: DictionaryObject, ref: ObjectRef) -> tuple[ObjectRef, DictionaryObject]:
    parent_ref = node.raw_get("/Parent")
    if not isinstance(parent_ref, IndirectObject):
        raise ValueError("widget parent must be indirect")
    parent = parent_ref.get_object()
    if not isinstance(parent, DictionaryObject):
        raise ValueError("widget parent must be a field dictionary")
    failure = trigger_failure(parent)
    if failure is not None:
        raise ValueError(f"widget parent: {failure}")
    kids = resolved_get(parent, "/Kids")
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
        field_type = resolved_get(current, "/FT")
        if field_type not in (None, *_TEXT_FIELDS):
            raise ValueError("widget field tree must be text or choice")
        text_field |= field_type in _TEXT_FIELDS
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


def _registered_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef | None:
    """Return the root field of a widget, or None when no field tree registers it."""
    current, current_ref = node, ref
    seen = {ref}
    for _ in range(_MAX_FIELD_DEPTH):
        if "/Parent" not in current:
            return current_ref
        parent_ref = current.raw_get("/Parent")
        parent = parent_ref.get_object() if isinstance(parent_ref, IndirectObject) else None
        kids = resolved_get(parent, "/Kids") if isinstance(parent, DictionaryObject) else None
        if not isinstance(kids, ArrayObject) or not _lists(kids, current_ref):
            return None
        current_ref, current = _field_parent(current, current_ref)
        if current_ref in seen:
            raise ValueError("widget field tree has a cycle")
        seen.add(current_ref)
    raise ValueError("widget field tree exceeds the supported depth")


def _lists(items: ArrayObject, ref: ObjectRef) -> bool:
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


def _named_field_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    """Qualify a terminal field whose ancestors only contribute partial field names."""
    if resolved_get(node, "/FT") not in (*_TEXT_FIELDS, "/Btn"):
        raise ValueError("widget must be a merged text, choice, or button field")
    if resolved_get(node, "/FT") == "/Btn":
        _qualified_button(node, node)
    root = _registered_root(node, ref)
    if root is None:
        raise ValueError("widget is not registered in its parent field")
    return root


def _drawn_root(node: DictionaryObject, ref: ObjectRef) -> ObjectRef:
    """Qualify the field tree of a widget that viewers draw without an appearance stream."""
    if "/Parent" in node and "/FT" in node and "/T" in node and _naming_parents(node):
        return _named_field_root(node, ref)
    if "/Parent" in node:
        if _inherited_field_type(node) == "/Btn":
            root_ref, root = _button_root(node, ref)
            _qualified_button(root, node)
            return root_ref
        return _field_root(node, ref)
    if resolved_get(node, "/FT") not in (*_TEXT_FIELDS, "/Btn", "/Sig"):
        raise ValueError("widget must be a merged text, choice, button, or signature field")
    if resolved_get(node, "/FT") == "/Btn":
        _qualified_button(node, node)
    return ref


def _widget_field(
    reader: PdfReader, node: DictionaryObject, ref: ObjectRef, *, appearance: bool
) -> bool:
    """Qualify a widget's field tree; return whether viewers may regenerate its appearance.

    A widget with an appearance stream that no AcroForm field tree registers is a static
    annotation that no viewer regenerates.
    """
    form = _acroform(reader)
    fields = resolved_get(form, "/Fields") if form is not None else None
    if appearance:
        root_ref = _registered_root(node, ref)
        if (
            form is None
            or root_ref is None
            or not isinstance(fields, ArrayObject)
            or not _lists(fields, root_ref)
        ):
            return False
    else:
        root_ref = _drawn_root(node, ref)
        if form is None:
            raise ValueError("widget AcroForm is not qualified")
        if not isinstance(fields, ArrayObject) or not _lists(fields, root_ref):
            raise ValueError("widget is not a root AcroForm field")
    failure = trigger_failure(form)
    if failure is not None:
        raise ValueError(f"widget AcroForm: {failure}")
    return regenerates_appearances(form)


def _pushbutton_field(node: DictionaryObject) -> None:
    flags = node.raw_get("/Ff") if "/Ff" in node else None
    if (
        not isinstance(flags, NumberObject)
        or not int(flags) & _PUSHBUTTON_FLAG
        or int(flags) & _RADIO_FLAG
        or any(key in node for key in ("/V", "/DV", "/AS"))
    ):
        raise ValueError("widget button is not a qualified pushbutton")


def _qualified_button(root: DictionaryObject, widget: DictionaryObject) -> None:
    # A field without /Ff has no flags set.
    flags = root.raw_get("/Ff") if "/Ff" in root else NumberObject(0)
    if not isinstance(flags, NumberObject) or int(flags) < 0:
        raise ValueError("widget button flags are invalid")
    if int(flags) & _PUSHBUTTON_FLAG:
        _pushbutton_field(root)
        if widget is not root and any(key in widget for key in ("/V", "/DV", "/AS")):
            raise ValueError("widget pushbutton has a field state")
        return
    value = root.raw_get("/V") if "/V" in root else None
    state = widget.raw_get("/AS") if "/AS" in widget else None
    if (
        not isinstance(value, NameObject)
        or not isinstance(state, NameObject)
        or ("/DV" in root and not isinstance(root.raw_get("/DV"), NameObject))
        or (widget is not root and any(key in widget for key in ("/V", "/DV", "/Ff")))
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
        if resolved_get(current, "/FT") not in (None, "/Btn"):
            raise ValueError("widget field tree is not a static button")
        if current is not node and any(key in current for key in ("/Subtype", "/AP")):
            raise ValueError("widget button parent is not a plain field")
        if "/Parent" not in current:
            if resolved_get(current, "/FT") != "/Btn":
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
    indirect = isinstance(mk, IndirectObject)
    if indirect:
        # The revision writes a direct copy; the shared object keeps its colors for other users.
        # Its strings are encrypted with its own object key, so they cannot move.
        if snapshot.inventory.encrypted:
            raise ValueError("indirect widget appearance characteristics of an encrypted file")
        mk = mk.get_object()
    if not isinstance(mk, DictionaryObject):
        raise ValueError("widget appearance characteristics must be a dictionary")
    raw = _entry(_object_entries(snapshot, ref), "/MK")
    raw = _referenced_value(snapshot, raw) if raw is not None and indirect else raw
    if raw is None or not raw.startswith(b"<<"):
        raise ValueError("widget appearance characteristics are not a dictionary")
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


def _qualified_annotation(node: DictionaryObject) -> None:
    failure = trigger_failure(node)
    if failure is not None:
        raise ValueError(f"annotation action: {failure}")


def _mapped_rgb(rgb: RGB8, operation: PaintOperation) -> RGB8:
    return operation.apply(ColorValue.from_rgb8(rgb, "DeviceRGB")).srgb8()


def _hex_string(data: bytes) -> bytes:
    return b"<" + data.hex().encode("ascii") + b">"


def _recolored_text(text: RichText, operation: PaintOperation) -> bytes | None:
    mapped = tuple(_mapped_rgb(color.rgb, operation) for color in text.colors)
    if mapped == tuple(color.rgb for color in text.colors):
        return None
    return text.render(mapped)


def _rich_text_entries(
    node: DictionaryObject, markup: str, operation: PaintOperation
) -> list[tuple[str, bytes]]:
    """Recolor /DS and /RC or /RV, giving the default style a color when none is declared."""
    entries = []
    rich = parse_rich_text(node[markup]) if markup in node else None
    style = parse_default_style(node["/DS"]) if "/DS" in node else None
    for name, text in ((markup, rich), ("/DS", style)):
        recolored = _recolored_text(text, operation) if text is not None else None
        if recolored is not None:
            entries.append((name, _hex_string(recolored)))
    black = _mapped_rgb(_BLACK, operation)
    if black != _BLACK and (style is None or not style.colors) and (rich or style):
        added = (
            style.with_default(black)
            if style is not None
            else encode_text(f"color:{hex_color(black)}", "pdfdoc")
        )
        entries.append(("/DS", _hex_string(added)))
    return entries


def _widget_rich_text(node: DictionaryObject, operation: PaintOperation) -> list[tuple[str, bytes]]:
    """Recolor a merged field's own rich text; rich text inherited from a parent is unsupported."""
    if not _rich_text_field(node):
        return []
    if "/Parent" in node and not any(key in node for key in ("/RV", "/DS")):
        raise ValueError("widget text uses inherited rich text")
    return _rich_text_entries(node, "/RV", operation)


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


def _default_appearance_entry(default: object, operation: PaintOperation) -> bytes | None:
    """Return the recolored default appearance string, or None when nothing changes."""
    if empty_default_appearance(default):
        return None
    appearance = parse_default_appearance(default)
    if not appearance.changes(operation.apply):
        return None
    return _hex_string(appearance.render(operation.apply))


def _direct_colors(
    node: DictionaryObject,
    selected: tuple[str, ...],
    operation: PaintOperation,
    inherited_da: object | None,
) -> list[tuple[str, bytes]]:
    entries = []
    for name in selected:
        if name == "/DA":
            default = node.raw_get(name) if "/DA" in node else inherited_da
            rendered = _default_appearance_entry(default, operation)
            if rendered is not None:
                entries.append((name, rendered))
            continue
        value = node.raw_get(name)
        if name == "/MK" or (isinstance(value, ArrayObject) and not value):
            continue
        current = _color(value)
        target = operation.apply(current)
        if target != current:
            entries.append((name, b"[" + target.operands() + b"]"))
    return entries


def _widget_entries(
    reader: PdfReader,
    annotation: AnnotationInventory,
    node: DictionaryObject,
    selected: tuple[str, ...],
    context: tuple[PaintOperation, _Source, bool],
) -> tuple[list[tuple[str, bytes]], tuple[str, ...]]:
    """Return a widget's /MK revision and the entries that its default appearance adds."""
    operation, snapshot, text = context
    regenerated = _widget_field(
        reader, node, annotation.ref, appearance=bool(annotation.appearances)
    )
    if (
        regenerated
        and text
        and "/DA" not in selected
        and _inherited_default_appearance(reader, node)
    ):
        # A regenerated check mark takes its color from the default appearance.
        selected = (*selected, "/DA")
    entries: list[tuple[str, bytes]] = []
    if "/MK" in selected:
        revised_mk = _widget_mk(node, annotation.ref, snapshot.get(), operation)
        if revised_mk is not None:
            drawn = regenerated or not annotation.appearances
            reason = _viewer_drawn_color(node, marked="/DA" in selected) if drawn else None
            if reason is not None:
                raise ValueError(reason)
            entries.append(("/MK", revised_mk))
    # A static widget is never regenerated, so field rich text cannot reach it.
    static = bool(annotation.appearances) and _registered_root(node, annotation.ref) is None
    if "/DA" in selected and not static:
        entries.extend(_widget_rich_text(node, operation))
    return entries, selected


def _revision(
    reader: PdfReader,
    annotation: AnnotationInventory,
    selected: tuple[str, ...],
    context: tuple[PaintOperation, _Source, bool],
) -> ObjectRevision | None:
    operation = context[0]
    node = IndirectObject(annotation.ref.number, annotation.ref.generation, reader).get_object()
    if not isinstance(node, DictionaryObject):
        raise ValueError("annotation is not a dictionary")
    _qualified_annotation(node)
    entries: list[tuple[str, bytes]] = []
    if annotation.subtype == "/Widget":
        entries, selected = _widget_entries(reader, annotation, node, selected, context)
    elif annotation.subtype == "/FreeText" and context[2]:
        entries.extend(_rich_text_entries(node, "/RC", operation))
    inherited_da = (
        _inherited_default_appearance(reader, node)
        if annotation.subtype == "/Widget" and "/DA" in selected and "/DA" not in node
        else None
    )
    entries.extend(_direct_colors(node, selected, operation, inherited_da))
    return ObjectRevision(annotation.ref, tuple(entries)) if entries else None


def _form_revision(
    reader: PdfReader, snapshot: _Source
) -> tuple[ObjectRevision | None, AnnotationFailure | None]:
    """Plan the removal of /XFA from a form whose AcroForm fields show the same content."""
    form = _acroform(reader)
    if form is None or "/XFA" not in form:
        return None, None
    fields = resolved_get(form, "/Fields")
    if not isinstance(fields, ArrayObject) or not fields:
        return None, AnnotationFailure(None, None, "dynamic XFA form has no AcroForm fields")
    root = reader.trailer.raw_get("/Root")
    catalog_node = reader.trailer["/Root"]
    raw = catalog_node.raw_get("/AcroForm") if isinstance(catalog_node, DictionaryObject) else None
    if isinstance(raw, IndirectObject):
        return ObjectRevision(ObjectRef(raw.idnum, raw.generation), (("/XFA", b"null"),)), None
    if not isinstance(root, IndirectObject):
        return None, AnnotationFailure(None, None, "document catalog is not indirect")
    catalog = ObjectRef(root.idnum, root.generation)
    form_raw = _entry(_object_entries(snapshot.get(), catalog), "/AcroForm")
    if form_raw is None or not form_raw.startswith(b"<<"):
        return None, AnnotationFailure(None, None, "AcroForm is not a direct dictionary")
    replaced = _raw_dict(_raw_entries_at(form_raw, 0), {"/XFA": b"null"})
    return ObjectRevision(catalog, (("/AcroForm", replaced),)), None


def _script_failure(
    reader: PdfReader, inventory: DocumentInventory, pages: range | tuple[int, ...]
) -> AnnotationFailure | None:
    """Reject document, form, and page scripts once selected pages hold form widgets."""
    if not any(
        annotation.subtype == "/Widget"
        for index in pages
        for annotation in inventory.page_annotations[index].annotations
    ):
        return None
    root = reader.trailer["/Root"]
    if not isinstance(root, DictionaryObject):
        return AnnotationFailure(None, None, "document catalog is not a dictionary")
    page_nodes = [page for page in reader.pages if isinstance(page, DictionaryObject)]
    failure = document_failure(root, page_nodes)
    return AnnotationFailure(None, None, f"document script: {failure}") if failure else None


def _unlocked(revision: ObjectRevision | None, locked: bool) -> ObjectRevision | None:
    """Refuse a widget revision while a signature's FieldMDP /Lock guards form fields."""
    if revision is not None and locked and {"/MK", "/DA"} & {name for name, _ in revision.entries}:
        raise ValueError("a signature locks form field changes")
    return revision


def plan_annotations(
    source: bytes, inventory: DocumentInventory, operation: ColorOperation, policy: TransformPolicy
) -> AnnotationEdits:
    """Plan typed annotation colors, consistent with their interpreted appearance streams."""
    if isinstance(operation, Background):
        return AnnotationEdits((), (), ())
    reader = strict_pypdf_reader(source, policy.inspection.password)
    snapshot = _Source(source, inventory.input_sha256, policy)
    context = (operation, snapshot, policy.selector.text)
    revisions: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[AnnotationFailure] = []
    pages = policy.pages or range(len(inventory.page_annotations))
    locked = inventory.signatures is not None and inventory.signatures.locked_fields
    for page_index in pages:
        for annotation in inventory.page_annotations[page_index].annotations:
            node = IndirectObject(
                annotation.ref.number, annotation.ref.generation, reader
            ).get_object()
            if isinstance(node, DictionaryObject) and invisible_annotation(node):
                continue
            selected = _annotation_entries(reader, annotation, policy)
            if not selected and not has_rich_text(node, annotation.subtype):
                continue
            try:
                revision = _unlocked(_revision(reader, annotation, selected, context), locked)
            except ValueError as error:
                failures.append(AnnotationFailure(page_index, annotation.ref, str(error)))
                continue
            if revision is not None:
                revisions[annotation.ref] = revision
                affected.add(page_index)
    form, form_failure = _form_revision(reader, snapshot)
    script_failure = _script_failure(reader, inventory, pages)
    failures.extend(item for item in (form_failure, script_failure) if item is not None)
    return AnnotationEdits(
        tuple(revisions.values()), tuple(sorted(affected)), tuple(failures), form
    )
