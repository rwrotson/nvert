import re
from typing import Final

# Under inversion c -> 1 - c, 1 - B(1 - b, 1 - s) equals the dual mode applied to b and s.
INVERSION_DUALS: Final[dict[str, str]] = {
    "/Normal": "/Normal",
    "/Compatible": "/Compatible",
    "/Multiply": "/Screen",
    "/Screen": "/Multiply",
    "/Darken": "/Lighten",
    "/Lighten": "/Darken",
    "/ColorDodge": "/ColorBurn",
    "/ColorBurn": "/ColorDodge",
    "/Overlay": "/Overlay",
    "/HardLight": "/HardLight",
    "/Hue": "/Hue",
    "/Saturation": "/Saturation",
    "/Color": "/Color",
    "/Luminosity": "/Luminosity",
}
NORMAL_BLEND_MODES: Final[frozenset[str]] = frozenset({"/Normal", "/Compatible"})

_NAME: Final[re.Pattern[bytes]] = re.compile(rb"/[A-Za-z]+")
_NAME_VALUE: Final[re.Pattern[bytes]] = re.compile(rb"\s*/[A-Za-z]+\s*")
_ARRAY_VALUE: Final[re.Pattern[bytes]] = re.compile(rb"\s*\[(?:\s*/[A-Za-z]+)+\s*\]\s*")


def blend_modes(raw: bytes) -> tuple[str, ...]:
    """Return the blend mode names of a direct /BM name or name array."""
    if _NAME_VALUE.fullmatch(raw) is None and _ARRAY_VALUE.fullmatch(raw) is None:
        raise ValueError("blend mode is not a direct name or name array")
    modes = tuple(match.decode("ascii") for match in _NAME.findall(raw))
    if any(mode not in INVERSION_DUALS for mode in modes):
        raise ValueError("blend mode has no inversion dual")
    return modes


def dual_blend_value(raw: bytes) -> bytes:
    """Return the raw /BM value with each mode replaced by its inversion dual."""
    blend_modes(raw)
    return _NAME.sub(
        lambda match: INVERSION_DUALS[match.group().decode("ascii")].encode("ascii"), raw
    )
