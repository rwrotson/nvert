import re
from collections.abc import Sequence
from typing import Final

from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf.entries import resolved_get

# Actions that navigate, submit, reset, or show fields without running a script.
_STATIC_ACTIONS: Final[frozenset[str]] = frozenset(
    {"/GoTo", "/GoToR", "/GoToE", "/URI", "/Named", "/ResetForm", "/SubmitForm", "/Hide", "/Thread"}
)
_MAX_ACTIONS: Final[int] = 64
_MAX_SCRIPT_BYTES: Final[int] = 1 << 20
_MAX_NAME_TREE_DEPTH: Final[int] = 16
# A script that names a color, an icon setter, or rich text, or that builds code at run time,
# could repaint what the transformation recolored. Escapes are decoded before the search.
_UNSAFE_SCRIPT: Final[re.Pattern[bytes]] = re.compile(
    rb"color|icon\s*\(|richvalue|defaultstyle|\beval\b|unescape|fromcharcode", re.IGNORECASE
)
_CODE_CONSTRUCTOR: Final[re.Pattern[bytes]] = re.compile(rb"\bFunction\s*\(")
_ESCAPE: Final[re.Pattern[bytes]] = re.compile(rb"\\u([0-9A-Fa-f]{4})|\\x([0-9A-Fa-f]{2})")
_NUMBER_FORMAT: Final[re.Pattern[bytes]] = re.compile(rb"AFNumber_Format\s*\(([^)]*)\)")
# AFNumber_Format draws negative numbers in red unless its negStyle argument is 0 or 2.
_BLACK_NEGATIVE_STYLES: Final[frozenset[bytes]] = frozenset({b"0", b"2"})
_NEG_STYLE_INDEX: Final[int] = 2


def _resolved(value: object) -> object:
    return value.get_object() if isinstance(value, IndirectObject) else value


def _script(value: object) -> bytes:
    value = _resolved(value)
    if isinstance(value, StreamObject):
        data = value.get_data()
    elif isinstance(value, TextStringObject):
        data = value.encode("utf-8")
    elif isinstance(value, ByteStringObject):
        data = bytes(value)
    else:
        raise ValueError("JavaScript action has no script")
    if len(data) > _MAX_SCRIPT_BYTES:
        raise ValueError("JavaScript action exceeds the supported length")
    return data


def script_failure(script: bytes) -> str | None:
    """Return why a script could change colors at run time, or None."""
    decoded = _ESCAPE.sub(
        lambda match: chr(int(match.group(1) or match.group(2), 16)).encode("utf-8"), script
    )
    if _UNSAFE_SCRIPT.search(decoded) or _CODE_CONSTRUCTOR.search(decoded):
        return "JavaScript may change colors"
    for match in _NUMBER_FORMAT.finditer(decoded):
        arguments = [item.strip() for item in match.group(1).split(b",")]
        if (
            len(arguments) <= _NEG_STYLE_INDEX
            or arguments[_NEG_STYLE_INDEX] not in _BLACK_NEGATIVE_STYLES
        ):
            return "number format may show negative values in red"
    return None


def _action_failure(action: DictionaryObject) -> str | None:
    kind = resolved_get(action, "/S")
    try:
        if kind == "/JavaScript":
            return script_failure(_script(resolved_get(action, "/JS")))
    except ValueError as error:
        return str(error)
    if kind not in _STATIC_ACTIONS:
        return "action type may change appearances"
    return None


def actions_failure(*roots: object) -> str | None:
    """Return why action dictionaries, /AA maps, or /Next chains could recolor content."""
    pending = list(roots)
    seen: set[int] = set()
    while pending:
        value = _resolved(pending.pop())
        if value is None or id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, ArrayObject):
            pending.extend(value)
            continue
        if not isinstance(value, DictionaryObject):
            return "action is not a dictionary"
        if len(seen) > _MAX_ACTIONS:
            return "action chain exceeds the supported length"
        failure = _action_failure(value)
        if failure is not None:
            return failure
        pending.append(resolved_get(value, "/Next"))
    return None


def trigger_failure(node: DictionaryObject) -> str | None:
    """Return why the /A action or /AA triggers of a dictionary could recolor content."""
    triggers = _resolved(resolved_get(node, "/AA"))
    roots: list[object] = [resolved_get(node, "/A")] if "/A" in node else []
    if triggers is not None:
        if not isinstance(triggers, DictionaryObject):
            return "additional actions are not a dictionary"
        roots.extend(triggers.get(key) for key in triggers)
    return actions_failure(*roots)


def _name_tree_values(node: object, depth: int = 0) -> list[object]:
    node = _resolved(node)
    if not isinstance(node, DictionaryObject) or depth > _MAX_NAME_TREE_DEPTH:
        raise ValueError("JavaScript name tree is invalid")
    values: list[object] = []
    names = _resolved(resolved_get(node, "/Names"))
    if isinstance(names, ArrayObject):
        values.extend(names[1::2])
    kids = _resolved(resolved_get(node, "/Kids"))
    if isinstance(kids, ArrayObject):
        for kid in kids:
            values.extend(_name_tree_values(kid, depth + 1))
    return values


def document_failure(root: DictionaryObject, pages: Sequence[DictionaryObject]) -> str | None:
    """Return why document, form, or page scripts could recolor annotations, or None."""
    roots: list[object] = []
    opening = _resolved(resolved_get(root, "/OpenAction"))
    if isinstance(opening, DictionaryObject):
        roots.append(opening)
    names = _resolved(resolved_get(root, "/Names"))
    if isinstance(names, DictionaryObject) and "/JavaScript" in names:
        try:
            roots.extend(_name_tree_values(resolved_get(names, "/JavaScript")))
        except ValueError as error:
            return str(error)
    for node in (root, _resolved(resolved_get(root, "/AcroForm")), *pages):
        failure = trigger_failure(node) if isinstance(node, DictionaryObject) else None
        if failure is not None:
            return failure
    return actions_failure(*roots)
