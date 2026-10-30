from collections.abc import Mapping
from typing import cast

from pypdf.generic import IndirectObject, PdfObject

# pypdf's DictionaryObject.get is dict.get, which returns indirect references unresolved; only
# item access resolves them. These helpers make the intended form explicit at each call.

# NameObject, NumberObject, and FloatObject also subclass str, int, and float.
type PdfValue = PdfObject | str | int | float


def resolved_get[T](
    dictionary: Mapping[str, object], key: str, default: T | None = None
) -> PdfValue | T | None:
    """Return a dictionary value with an indirect reference resolved."""
    value = dictionary.get(key, default)
    if isinstance(value, IndirectObject):
        return value.get_object()
    return cast(PdfValue | T | None, value)


def unresolved_get(dictionary: Mapping[str, object], key: str) -> PdfObject | None:
    """Return a dictionary value without resolving an indirect reference."""
    value = dictionary.get(key)
    return value if isinstance(value, PdfObject) else None
