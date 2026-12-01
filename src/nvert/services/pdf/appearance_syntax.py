import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    FloatObject,
    IndirectObject,
    NumberObject,
    TextStringObject,
)

from nvert.services.pdf.colors import ColorFamily, ColorValue, parse_number
from nvert.services.pdf.entries import resolved_get

_DA_LIMIT: Final[int] = 4096
_DA_WHITESPACE: Final[bytes] = b"\x00\t\n\f\r "
# Arrays, names (an empty name included), numbers, and operators of a default appearance.
_DA_TOKEN: Final[re.Pattern[bytes]] = re.compile(
    rb"\[[^\[\]]*\]|/[^\x00\t\n\f\r ()<>\[\]{}/%]*|[+-]?(?:\d+\.?\d*|\.\d+)|[A-Za-z*'\"]+"
)
_IMPLICIT_BLACK: Final[ColorValue] = ColorValue("DeviceGray", (Decimal(0),))
_FILL_OPERATORS: Final[Mapping[bytes, int]] = {b"g": 1, b"rg": 3}
_STROKE_OPERATORS: Final[Mapping[bytes, int]] = {b"G": 1, b"RG": 3}
_CMYK_OPERATORS: Final[frozenset[bytes]] = frozenset({b"k", b"K"})
_CMYK_COMPONENTS: Final[int] = 4
_SPACE_OPERATORS: Final[frozenset[bytes]] = frozenset({b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN"})
# Marks a color instruction in the shape of a default appearance.
_COLOR_SLOT: Final[tuple[bytes, ...]] = (b"<color>",)

type Instruction = tuple[tuple[bytes, ...], bytes]


@dataclass(frozen=True, slots=True)
class DefaultAppearance:
    """Describe a default appearance program and its device colors."""

    instructions: tuple[Instruction, ...]
    # Instruction index, stroke flag, and color of each valid Gray or RGB color instruction.
    colors: tuple[tuple[int, bool, ColorValue], ...]

    @property
    def fill(self) -> ColorValue:
        """Return the text fill color: the last valid fill instruction, or the initial black."""
        fills = [color for _, stroke, color in self.colors if not stroke]
        return fills[-1] if fills else _IMPLICIT_BLACK

    @property
    def explicit_fill(self) -> bool:
        """Report whether a valid instruction sets the fill color."""
        return any(not stroke for _, stroke, _ in self.colors)

    def shape(self) -> tuple[Instruction, ...]:
        """Return the instructions with each recolorable color replaced by a marker."""
        slots = {index: stroke for index, stroke, _ in self.colors}
        return tuple(
            (_COLOR_SLOT, b"G" if slots[index] else b"g") if index in slots else instruction
            for index, instruction in enumerate(self.instructions)
        )

    def changes(self, mapping: Callable[[ColorValue], ColorValue]) -> bool:
        """Report whether mapping changes a color, including the initial black fill."""
        colors = [color for _, _, color in self.colors]
        if not self.explicit_fill:
            colors.append(_IMPLICIT_BLACK)
        return any(mapping(color) != color for color in colors)

    def render(self, mapping: Callable[[ColorValue], ColorValue]) -> bytes:
        """Write the program with mapped colors, adding a fill when none is set."""
        replaced = {index: (stroke, mapping(color)) for index, stroke, color in self.colors}
        parts = []
        for index, (operands, operator) in enumerate(self.instructions):
            if index in replaced:
                stroke, color = replaced[index]
                parts.append(_color_instruction(color, stroke=stroke))
            else:
                parts.append(b" ".join((*operands, operator)))
        if not self.explicit_fill:
            parts.append(_color_instruction(mapping(_IMPLICIT_BLACK), stroke=False))
        return b" ".join(parts)


def _color_instruction(color: ColorValue, *, stroke: bool) -> bytes:
    operator = b"g" if color.family == "DeviceGray" else b"rg"
    return color.operands() + b" " + (operator.upper() if stroke else operator)


def _appearance_bytes(value: object) -> bytes:
    if isinstance(value, ByteStringObject):
        return bytes(value)
    if isinstance(value, TextStringObject):
        return value.original_bytes
    raise ValueError("default appearance must be a direct PDF string")


def _device_color(operands: tuple[bytes, ...], count: int) -> ColorValue | None:
    """Return a Gray or RGB color, or None for operands a viewer would not apply exactly."""
    if len(operands) != count:
        return None
    try:
        components = tuple(parse_number(token) for token in operands)
    except ValueError:
        return None
    if any(not 0 <= component <= 1 for component in components):
        return None
    family: ColorFamily = "DeviceGray" if count == 1 else "DeviceRGB"
    return ColorValue(family, components)


# Annotation flags that keep an annotation off the screen: Hidden and NoView.
_INVISIBLE_FLAGS: Final[int] = 2 | 32
_RECT_ITEMS: Final[int] = 4


def invisible_annotation(node: DictionaryObject) -> bool:
    """Report whether viewers never draw an annotation: hidden flags or a zero-area /Rect."""
    flags = resolved_get(node, "/F")
    if isinstance(flags, NumberObject) and int(flags) & _INVISIBLE_FLAGS:
        return True
    rect = resolved_get(node, "/Rect")
    if isinstance(rect, IndirectObject):
        rect = rect.get_object()
    if not isinstance(rect, ArrayObject) or len(rect) != _RECT_ITEMS:
        return False
    if not all(isinstance(item, (NumberObject, FloatObject)) for item in rect):
        return False
    x0, y0, x1, y1 = (float(item) for item in rect)
    return x0 == x1 or y0 == y1


def has_rich_text(node: object, subtype: str | None) -> bool:
    """Report whether a FreeText or Widget annotation holds rich text of its own."""
    keys = {"/FreeText": ("/RC", "/DS"), "/Widget": ("/RV", "/DS")}.get(subtype or "", ())
    return isinstance(node, DictionaryObject) and any(key in node for key in keys)


def regenerates_appearances(form: DictionaryObject) -> bool:
    """Report whether viewers regenerate field appearances; only a false flag rules it out."""
    if "/NeedAppearances" not in form:
        return False
    flag = resolved_get(form, "/NeedAppearances")
    return not isinstance(flag, BooleanObject) or bool(flag.value)


def empty_default_appearance(value: object) -> bool:
    """Report whether a default appearance string selects nothing, so it has no color."""
    return not _appearance_bytes(value).strip(_DA_WHITESPACE)


def _instructions(raw: bytes) -> tuple[Instruction, ...]:
    instructions: list[Instruction] = []
    operands: list[bytes] = []
    cursor = 0
    while True:
        while cursor < len(raw) and raw[cursor] in _DA_WHITESPACE:
            cursor += 1
        if cursor >= len(raw):
            break
        match = _DA_TOKEN.match(raw, cursor)
        if match is None:
            raise ValueError("default appearance has an unsupported token")
        token = match.group()
        cursor = match.end()
        if token[:1].isalpha() or token[:1] in b"*'\"":
            instructions.append((tuple(operands), token))
            operands = []
        else:
            operands.append(token)
    if operands:
        raise ValueError("default appearance ends with operands")
    return tuple(instructions)


def parse_default_appearance(value: object) -> DefaultAppearance:
    """Parse a default appearance and the Gray and RGB colors it sets.

    Color instructions with invalid operands stay as they are; a program without a valid fill
    shows the initial black, which a rendered fill follows.
    """
    raw = _appearance_bytes(value)
    if len(raw) > _DA_LIMIT:
        raise ValueError("default appearance exceeds the supported length")
    instructions = _instructions(raw)
    colors = []
    for index, (operands, operator) in enumerate(instructions):
        if operator in _SPACE_OPERATORS:
            raise ValueError("unsupported default appearance color operator")
        if operator in _CMYK_OPERATORS and len(operands) == _CMYK_COMPONENTS:
            raise ValueError("default appearance CMYK color requires a source profile")
        count = _FILL_OPERATORS.get(operator) or _STROKE_OPERATORS.get(operator)
        color = _device_color(operands, count) if count is not None else None
        if color is not None:
            colors.append((index, operator in _STROKE_OPERATORS, color))
    return DefaultAppearance(instructions, tuple(colors))
