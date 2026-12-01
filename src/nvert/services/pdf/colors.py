import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Final, Literal

type RGB8 = tuple[int, int, int]
type ColorFamily = Literal["DeviceGray", "DeviceRGB"]

# PDF real and integer syntax: an optional sign, digits, and at most one period.
_PDF_NUMBER: Final[re.Pattern[bytes]] = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
_ZERO: Final[Decimal] = Decimal(0)
_ONE: Final[Decimal] = Decimal(1)
_CHANNEL_MAX: Final[Decimal] = Decimal(255)
# Six decimal places represent every 8-bit channel exactly after quantization.
_TARGET_PLACES: Final[Decimal] = Decimal("0.000001")
COMPONENTS: Final[dict[ColorFamily, int]] = {"DeviceGray": 1, "DeviceRGB": 3}


def parse_number(raw: bytes) -> Decimal:
    """Parse a PDF numeric token exactly, rejecting non-PDF spellings."""
    if _PDF_NUMBER.fullmatch(raw) is None:
        raise ValueError("invalid PDF number")
    return Decimal(raw.decode("ascii"))


def clamp(value: Decimal) -> Decimal:
    """Clamp a color component to the [0, 1] range that PDF device spaces apply."""
    return min(max(value, _ZERO), _ONE)


def complement(value: Decimal) -> Decimal:
    """Return the encoded complement of a clamped component."""
    bounded = clamp(value)
    parts = bounded.as_tuple()
    with localcontext() as context:
        context.prec = max(context.prec, len(parts.digits) - int(parts.exponent) + 1)
        return _ONE - bounded


def quantize(value: Decimal) -> int:
    """Map a component to 8 bits with floor(255 * clamp(c) + 0.5)."""
    numerator, denominator = clamp(value).as_integer_ratio()
    return (2 * 255 * numerator + denominator) // (2 * denominator)


def channel(value: int) -> Decimal:
    """Return a component that quantizes back to the 8-bit channel value."""
    if not 0 <= value <= 255:  # noqa: PLR2004 - 8-bit channel bound
        raise ValueError("channel must be between 0 and 255")
    return (Decimal(value) / _CHANNEL_MAX).quantize(_TARGET_PLACES, ROUND_HALF_EVEN)


def format_number(value: Decimal) -> bytes:
    """Write a component as a plain PDF real without exponent or trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"-0", ""}:
        text = "0"
    return text.encode("ascii")


@dataclass(frozen=True, slots=True)
class ColorValue:
    """A device color with exact components under the screen-sRGB assumption."""

    family: ColorFamily
    components: tuple[Decimal, ...]

    def __post_init__(self) -> None:
        if len(self.components) != COMPONENTS[self.family]:
            raise ValueError("component count does not match the color family")

    @classmethod
    def black(cls, family: ColorFamily) -> ColorValue:
        """Return the initial black of a device family."""
        return cls(family, (_ZERO,) * COMPONENTS[family])

    @classmethod
    def from_rgb8(cls, rgb: RGB8, family: ColorFamily) -> ColorValue:
        """Represent an 8-bit sRGB triplet, as gray when the family is gray and it is neutral."""
        if family == "DeviceGray" and rgb[0] == rgb[1] == rgb[2]:
            return cls("DeviceGray", (channel(rgb[0]),))
        return cls("DeviceRGB", tuple(channel(item) for item in rgb))

    def srgb8(self) -> RGB8:
        """Quantize to an 8-bit encoded sRGB triplet."""
        if self.family == "DeviceGray":
            gray = quantize(self.components[0])
            return gray, gray, gray
        red, green, blue = (quantize(item) for item in self.components)
        return red, green, blue

    def inverted(self) -> ColorValue:
        """Return the encoded complement in the same family."""
        return ColorValue(self.family, tuple(complement(item) for item in self.components))

    def operands(self) -> bytes:
        """Write the components as space-separated PDF operands."""
        return b" ".join(format_number(item) for item in self.components)
