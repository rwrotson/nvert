import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, final

from pyhanko.pdf_utils import generic
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.generic import BooleanObject, IndirectObject, NameObject

from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import InspectionError, RejectionCode
from nvert.services.pdf.types import Box, ObjectRef, PageGeometry, PageGroup

_INHERITED: Final[frozenset[str]] = frozenset({"/MediaBox", "/CropBox", "/Rotate"})
_OWN: Final[frozenset[str]] = frozenset({"/UserUnit", "/Group"})
_RECTANGLE: Final[int] = 4
_ROTATION_STEP: Final[int] = 90
_FULL_TURN: Final[int] = 360
_ICC_SPACE_LENGTH: Final[int] = 2
# pypdf parses reals as floats; exact values come from pyHanko's decimals.
_TOLERANCE: Final[float] = 1e-9

type _FloatBox = tuple[float, float, float, float]


@final
@dataclass(frozen=True, slots=True)
class _View:
    """Page geometry as one parser reads it, comparable across parsers."""

    media: _FloatBox | None
    crop: _FloatBox | None
    crop_present: bool
    rotate: int | None
    unit: float | None
    group: PageGroup | None


def _chain(first: object, parent: Callable[[object], object]) -> Iterator[object]:
    node, seen = first, set[int]()
    while isinstance(node, dict) and id(node) not in seen:
        seen.add(id(node))
        yield node
        node = parent(node)


def _entries(nodes: Iterator[object]) -> dict[str, object]:
    """Return a page's own entries and the inheritable ones from its nearest ancestor."""
    values: dict[str, object] = {}
    for depth, node in enumerate(nodes):
        assert isinstance(node, dict)  # noqa: S101 - _chain yields dictionaries only
        for key in node:
            name = str(key)
            if name not in values and (name in _INHERITED or (depth == 0 and name in _OWN)):
                values[name] = node[key]
    return values


def _resolve(value: object) -> object:
    if isinstance(value, (IndirectObject, generic.IndirectObject)):
        value = value.get_object()
    # pyHanko wraps objects of an encrypted document until they are read.
    if isinstance(value, generic.DecryptedObjectProxy):
        return value.decrypted
    return value


def _number(value: object) -> Decimal | float | None:
    value = _resolve(value)
    if isinstance(value, (bool, BooleanObject, generic.BooleanObject)):
        return None
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    if isinstance(value, float):
        return value
    return None


def _exact_box(value: object) -> Box | None:
    if not isinstance(value, list) or len(value) != _RECTANGLE:
        return None
    numbers = [_number(item) for item in value]
    if not all(isinstance(item, Decimal) and item.is_finite() for item in numbers):
        return None
    x0, y0, x1, y1 = (Decimal(item) for item in numbers if item is not None)
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _float_box(value: object) -> _FloatBox | None:
    if not isinstance(value, list) or len(value) != _RECTANGLE:
        return None
    numbers = [_number(item) for item in value]
    if any(item is None for item in numbers):
        return None
    # pypdf rejects numeric tokens longer than 64 bytes, so the floats are finite.
    x0, y0, x1, y1 = (float(item) for item in numbers if item is not None)
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _rotation(value: object) -> int | None:
    value = _resolve(value)
    # /Rotate is an integer; both parsers' integer objects subclass int.
    if isinstance(value, bool) or not isinstance(value, int) or value % _ROTATION_STEP:
        return None
    return int(value) % _FULL_TURN


def _unit(value: object) -> float | None:
    number = _number(value)
    if number is None or not math.isfinite(float(number)) or number <= 0:
        return None
    return float(number)


def _group(value: object) -> PageGroup | None:
    if not isinstance(value, dict):
        return None
    space = _resolve(resolved_get(value, "/CS"))
    knockout = _resolve(resolved_get(value, "/K"))
    if isinstance(knockout, BooleanObject):
        knocks_out = knockout.value
    else:
        knocks_out = isinstance(knockout, generic.BooleanObject) and knockout == True  # noqa: E712 - pyHanko BooleanObject
    family, components = _group_space(space)
    return PageGroup(
        space=family, space_present=space is not None, knockout=knocks_out, components=components
    )


def _group_space(space: object) -> tuple[str | None, int | None]:
    """Return the family of a group color space and the /N of an ICCBased space."""
    if isinstance(space, (NameObject, generic.NameObject)):
        return str(space), None
    if not isinstance(space, list) or not space:
        return None, None
    family = _resolve(space[0])
    if not isinstance(family, (NameObject, generic.NameObject)):
        return None, None
    components = None
    if str(family) == "/ICCBased" and len(space) == _ICC_SPACE_LENGTH:
        stream = _resolve(space[1])
        count = _resolve(resolved_get(stream, "/N")) if isinstance(stream, dict) else None
        if isinstance(count, int) and not isinstance(count, bool):
            components = int(count)
    return str(family), components


def _view(entries: dict[str, object]) -> _View:
    return _View(
        media=_float_box(resolved_get(entries, "/MediaBox")),
        crop=_float_box(resolved_get(entries, "/CropBox")),
        crop_present="/CropBox" in entries,
        rotate=_rotation(resolved_get(entries, "/Rotate", 0)),
        unit=_unit(resolved_get(entries, "/UserUnit", 1)),
        group=_group(resolved_get(entries, "/Group")),
    )


def _close(first: _FloatBox | float | None, second: _FloatBox | float | None) -> bool:
    if first is None or second is None:
        return first is second
    left = first if isinstance(first, tuple) else (first,)
    right = second if isinstance(second, tuple) else (second,)
    return all(
        math.isclose(a, b, rel_tol=_TOLERANCE, abs_tol=_TOLERANCE)
        for a, b in zip(left, right, strict=True)
    )


def _agree(first: _View, second: _View) -> bool:
    return (
        _close(first.media, second.media)
        and _close(first.crop, second.crop)
        and _close(first.unit, second.unit)
        and (first.crop_present, first.rotate, first.group)
        == (second.crop_present, second.rotate, second.group)
    )


def _intersection(first: Box, second: Box) -> Box | None:
    box = (
        max(first[0], second[0]),
        max(first[1], second[1]),
        min(first[2], second[2]),
        min(first[3], second[3]),
    )
    return box if box[0] < box[2] and box[1] < box[3] else None


def _parent(node: object) -> object:
    # Both parsers dereference indirect values on item access.
    return node["/Parent"] if isinstance(node, dict) and "/Parent" in node else None


def _page_geometry(
    primary: PdfFileReader, independent: PdfReader, page: ObjectRef
) -> PageGeometry | None:
    exact = _entries(
        _chain(
            # pyHanko's reader is untyped.
            primary.get_object(generic.Reference(page.number, page.generation)),  # type: ignore[no-untyped-call]
            _parent,
        )
    )
    other = _entries(
        _chain(
            independent.get_object(IndirectObject(page.number, page.generation, independent)),
            _parent,
        )
    )
    view = _view(exact)
    if not _agree(view, _view(other)):
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "page geometry differs")
    media = _exact_box(resolved_get(exact, "/MediaBox"))
    crop = _exact_box(resolved_get(exact, "/CropBox"))
    unit = _number(resolved_get(exact, "/UserUnit", 1))
    if (
        media is None
        or view.media is None
        or view.rotate is None
        or view.unit is None
        or not isinstance(unit, Decimal)
    ):
        return None
    # An invalid CropBox is ignored by viewers, which then show the MediaBox.
    visible = _intersection(media, crop) if crop is not None else media
    if visible is None or media[0] >= media[2] or media[1] >= media[3]:
        return None
    return PageGeometry(
        media_box=media, crop_box=visible, rotate=view.rotate, user_unit=unit, group=view.group
    )


def page_geometry(
    primary: PdfFileReader, independent: PdfReader, pages: tuple[ObjectRef, ...]
) -> tuple[PageGeometry | None, ...]:
    """Read each page's effective boxes, rotation, unit, and group with two parsers."""
    return tuple(_page_geometry(primary, independent, page) for page in pages)
