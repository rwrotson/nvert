import re
from dataclasses import dataclass
from decimal import Decimal

from pypdf.generic import BooleanObject, ByteStringObject, DictionaryObject, TextStringObject

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, parse_number

_DA_LIMIT = 4096
_DA_WHITESPACE = b"\x00\t\n\f\r "
_FONT_NAME = re.compile(rb"/[A-Za-z0-9_.+#-]+\Z")
_FONT_OPCODE_INDEX = 2
_IMPLICIT_BLACK = ColorValue("DeviceGray", (Decimal(0),))


@dataclass(frozen=True, slots=True)
class DefaultAppearance:
    """Describe a qualified font and fill color program."""

    font_name: bytes
    font_size: bytes
    color: ColorValue
    color_first: bool

    def render(self, color: ColorValue) -> bytes:
        """Write the same font and instruction order with a new fill color."""
        font = b" ".join((self.font_name, self.font_size, b"Tf"))
        op = b"g" if color.family == "DeviceGray" else b"rg"
        fill = color.operands() + b" " + op
        return fill + b" " + font if self.color_first else font + b" " + fill


def _appearance_bytes(value: object) -> bytes:
    if isinstance(value, ByteStringObject):
        return bytes(value)
    if isinstance(value, TextStringObject):
        return value.original_bytes
    raise ValueError("default appearance must be a direct PDF string")


def _default_fill(tokens: list[bytes]) -> ColorValue:
    op = tokens[-1]
    if op not in (b"g", b"rg") or len(tokens) != (2 if op == b"g" else 4):
        raise ValueError("unsupported default appearance color operator")
    try:
        components = tuple(parse_number(token) for token in tokens[:-1])
    except ValueError as error:
        raise ValueError("default appearance has invalid operands") from error
    if any(not 0 <= component <= 1 for component in components):
        raise ValueError("default appearance color is outside [0, 1]")
    family: ColorFamily = "DeviceGray" if op == b"g" else "DeviceRGB"
    return ColorValue(family, components)


def regenerates_appearances(form: DictionaryObject) -> bool:
    """Report whether viewers regenerate field appearances; only a false flag rules it out."""
    if "/NeedAppearances" not in form:
        return False
    flag = form.get("/NeedAppearances")
    return not isinstance(flag, BooleanObject) or bool(flag.value)


def empty_default_appearance(value: object) -> bool:
    """Report whether a default appearance string selects nothing, so it has no color."""
    return not _appearance_bytes(value).strip(_DA_WHITESPACE)


def parse_default_appearance(value: object) -> DefaultAppearance:
    """Parse a default appearance with one font and at most one device fill color.

    A font without a fill color shows the initial black, which a new color follows.
    """
    raw = _appearance_bytes(value)
    if len(raw) > _DA_LIMIT:
        raise ValueError("default appearance exceeds the supported length")
    tokens = re.split(rb"[\x00\t\n\f\r ]+", raw.strip(_DA_WHITESPACE))
    if len(tokens) == _FONT_OPCODE_INDEX + 1 and tokens[-1] == b"Tf":
        font_name, font_size = _font(tokens)
        return DefaultAppearance(font_name, font_size, _IMPLICIT_BLACK, color_first=False)
    if len(tokens) not in (5, 7) or b"Tf" not in tokens:
        raise ValueError("default appearance needs one font and one device fill color")
    font_index = tokens.index(b"Tf")
    if font_index not in (_FONT_OPCODE_INDEX, len(tokens) - 1):
        raise ValueError("default appearance has unsupported instructions")
    font = tokens[font_index - _FONT_OPCODE_INDEX : font_index + 1]
    fill = (
        tokens[font_index + 1 :]
        if font_index == _FONT_OPCODE_INDEX
        else tokens[: font_index - _FONT_OPCODE_INDEX]
    )
    font_name, font_size = _font(font)
    return DefaultAppearance(
        font_name, font_size, _default_fill(fill), font_index != _FONT_OPCODE_INDEX
    )


def _font(tokens: list[bytes]) -> tuple[bytes, bytes]:
    if _FONT_NAME.fullmatch(tokens[0]) is None:
        raise ValueError("default appearance font name is unsupported")
    try:
        if parse_number(tokens[1]) < 0:
            raise ValueError("negative font size")
    except ValueError as error:
        raise ValueError("default appearance has invalid operands") from error
    return tokens[0], tokens[1]
