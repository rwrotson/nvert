import codecs
import re
from dataclasses import dataclass
from typing import Final, NoReturn
from xml.parsers import expat

from pypdf.generic import ByteStringObject, TextStringObject, create_string_object

from nvert.services.pdf.colors import RGB8

_MAX_RICH_TEXT: Final[int] = 1 << 16
_UTF16_BOM: Final[bytes] = codecs.BOM_UTF16_BE
_UTF8_BOM: Final[bytes] = codecs.BOM_UTF8
# A CSS declaration of a property that ends in "color", with its value up to the next
# declaration, attribute quote, or tag.
_COLOR_DECLARATION: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w-])([\w-]*color)\s*:\s*([^;\"'<>]*)", re.IGNORECASE
)
_COLOR_ATTRIBUTE: Final[re.Pattern[str]] = re.compile(r"(?<![\w-])color\s*=", re.IGNORECASE)
_HEX_COLOR: Final[re.Pattern[str]] = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_RGB_COLOR: Final[re.Pattern[str]] = re.compile(
    r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", re.IGNORECASE
)
_MAX_CHANNEL: Final[int] = 255
_SHORT_HEX: Final[int] = 3
_FINAL: Final[bool] = True


@dataclass(frozen=True, slots=True)
class StyleColor:
    """Locate one CSS color value in decoded rich text."""

    start: int
    end: int
    rgb: RGB8


@dataclass(frozen=True, slots=True)
class RichText:
    """Hold decoded rich text, its colors, and the encoding to write it back with."""

    text: str
    colors: tuple[StyleColor, ...]
    encoding: str

    def render(self, colors: tuple[RGB8, ...]) -> bytes:
        """Write the text with each color value replaced, in the original encoding."""
        if len(colors) != len(self.colors):
            raise ValueError("rich text color count differs")
        parts: list[str] = []
        cursor = 0
        for located, rgb in zip(self.colors, colors, strict=True):
            parts.extend((self.text[cursor : located.start], hex_color(rgb)))
            cursor = located.end
        parts.append(self.text[cursor:])
        return encode_text("".join(parts), self.encoding)

    def with_default(self, rgb: RGB8) -> bytes:
        """Write a default style that ends with an added color declaration."""
        text = self.text.rstrip()
        separator = "" if not text or text.endswith(";") else ";"
        return encode_text(f"{text}{separator}color:{hex_color(rgb)}", self.encoding)


def hex_color(rgb: RGB8) -> str:
    """Format an 8-bit sRGB color as a CSS hex color."""
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def encode_text(text: str, encoding: str) -> bytes:
    """Encode text as a PDF text string in the original encoding, as UTF-16BE if it cannot."""
    if encoding == "pdfdoc":
        # pypdf writes PDFDocEncoding when every character has a code, otherwise UTF-16BE.
        return bytes(TextStringObject(text).get_original_bytes())
    if encoding == "utf-8":
        return _UTF8_BOM + text.encode("utf-8")
    return _UTF16_BOM + text.encode("utf-16-be")


def _decoded(value: object) -> tuple[str, str]:
    if isinstance(value, TextStringObject):
        raw = value.get_original_bytes()
    elif isinstance(value, ByteStringObject):
        raw = bytes(value)
    else:
        raise ValueError("rich text must be a direct PDF string")
    if len(raw) > _MAX_RICH_TEXT:
        raise ValueError("rich text exceeds the supported length")
    if raw.startswith(_UTF16_BOM):
        return raw[len(_UTF16_BOM) :].decode("utf-16-be"), "utf-16"
    if raw.startswith(_UTF8_BOM):
        return raw[len(_UTF8_BOM) :].decode("utf-8"), "utf-8"
    decoded = create_string_object(raw)
    if not isinstance(decoded, TextStringObject):
        raise ValueError("rich text is not a text string")
    return str(decoded), "pdfdoc"


def _rgb(value: str) -> RGB8:
    value = value.strip()
    match = _HEX_COLOR.fullmatch(value)
    if match is not None:
        digits = match.group(1)
        if len(digits) == _SHORT_HEX:
            digits = "".join(digit * 2 for digit in digits)
        return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)
    match = _RGB_COLOR.fullmatch(value)
    if match is not None:
        channels = tuple(int(item) for item in match.groups())
        if all(channel <= _MAX_CHANNEL for channel in channels):
            return channels[0], channels[1], channels[2]
    raise ValueError("rich text color is not a hex or rgb() color")


def _style_colors(text: str) -> tuple[StyleColor, ...]:
    if _COLOR_ATTRIBUTE.search(text):
        raise ValueError("rich text uses a color attribute")
    colors = []
    for match in _COLOR_DECLARATION.finditer(text):
        if match.group(1).lower() != "color":
            raise ValueError("rich text uses an unsupported color property")
        value = match.group(2)
        stripped = value.rstrip()
        start = match.start(2)
        colors.append(StyleColor(start, start + len(stripped), _rgb(stripped)))
    return tuple(colors)


def _check_markup(text: str) -> None:
    """Parse XHTML rich text without document type declarations or entity definitions."""

    def refuse(*_: object) -> NoReturn:
        raise ValueError("rich text declares a document type or entity")

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse
    try:
        parser.Parse(text, _FINAL)
    except expat.ExpatError as error:
        raise ValueError("rich text is not well-formed XML") from error


def parse_default_style(value: object) -> RichText:
    """Parse a /DS default style string and its color declarations."""
    text, encoding = _decoded(value)
    return RichText(text, _style_colors(text), encoding)


def parse_rich_text(value: object) -> RichText:
    """Parse /RC or /RV XHTML rich text and the color declarations of its style attributes."""
    text, encoding = _decoded(value)
    _check_markup(text)
    return RichText(text, _style_colors(text), encoding)
