import hashlib
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf.colors import ColorFamily, clamp
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import RejectionCode
from nvert.services.pdf.functions import FunctionError, PdfFunction, parse_function
from nvert.services.pdf.types import ObjectRef

# "cmyk_formula" is the ISO 32000 DeviceCMYK conversion, computed without a profile.
type CieKind = Literal["icc", "calgray", "calrgb", "lab", "cmyk_formula"]
type DeviceFamily = Literal["DeviceGray", "DeviceRGB", "DeviceCMYK"]
type Components = tuple[Decimal, ...]
type StreamDecoder = Callable[[ObjectRef], bytes]

DEVICE_CHANNELS: Final[dict[DeviceFamily, int]] = {"DeviceGray": 1, "DeviceRGB": 3, "DeviceCMYK": 4}
_ICC_CHANNELS: Final[frozenset[int]] = frozenset({1, 3, 4})
_MISSING_CMYK: Final[str] = "DeviceCMYK requires a source profile"
_ZERO: Final[Decimal] = Decimal(0)
_ONE: Final[Decimal] = Decimal(1)
_HUNDRED: Final[Decimal] = Decimal(100)
_BYTE: Final[Decimal] = Decimal(255)
_MAX_COLORANTS: Final[int] = 32
_MAX_HIVAL: Final[int] = 255


class SpaceError(Exception):
    """Report a color space that cannot be resolved or is not supported."""

    def __init__(self, code: RejectionCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def _unsupported(message: str) -> SpaceError:
    return SpaceError(RejectionCode.UNSUPPORTED_COLOR_SPACE, message)


@dataclass(frozen=True, slots=True)
class CieSpec:
    """A CIE-based space that native code converts to screen colors."""

    kind: CieKind
    channels: int
    # Flat CalGray, CalRGB, or Lab parameters for `nvert_native.convert_space_colors`.
    parameters: tuple[float, ...] = ()
    # The profile stream and its decoded hash for ICCBased spaces.
    stream: ObjectRef | None = None
    sha256: str = ""

    @property
    def screen_family(self) -> ColorFamily:
        """Return the device family of the equivalent screen color."""
        return "DeviceGray" if self.channels == 1 else "DeviceRGB"

    def bounds(self) -> tuple[tuple[Decimal, Decimal], ...]:
        """Return the range of each source component."""
        if self.kind != "lab":
            return ((_ZERO, _ONE),) * self.channels
        amin, amax, bmin, bmax = (Decimal(repr(item)) for item in self.parameters[3:])
        return ((_ZERO, _HUNDRED), (amin, amax), (bmin, bmax))

    def clamp(self, components: Components) -> Components:
        """Clamp components to the space's range, as PDF requires."""
        return tuple(
            min(max(value, low), high)
            for value, (low, high) in zip(components, self.bounds(), strict=True)
        )


CMYK_FORMULA: Final[CieSpec] = CieSpec("cmyk_formula", 4)


@dataclass(frozen=True, slots=True)
class DeviceSpace:
    """A device space and the CIE-based space that defines it, if any.

    DeviceGray and DeviceRGB have one only under DefaultGray or DefaultRGB. DeviceCMYK has a
    source profile except when it is the unused alternate of a None colorant.
    """

    family: DeviceFamily
    default: CieSpec | None = None


@dataclass(frozen=True, slots=True)
class CieSpace:
    """ICCBased, CalGray, CalRGB, or Lab."""

    spec: CieSpec


type BaseSpace = DeviceSpace | CieSpace


@dataclass(frozen=True, slots=True, eq=False)
class IndexedSpace:
    """An Indexed space over a device or CIE-based base."""

    base: BaseSpace
    hival: int
    lookup: bytes


@dataclass(frozen=True, slots=True, eq=False)
class ColorantSpace:
    """Separation or DeviceN; a space that names only None paints nothing."""

    family: Literal["Separation", "DeviceN"]
    channels: int
    alternate: BaseSpace
    function: PdfFunction | None


@dataclass(frozen=True, slots=True)
class PatternSpace:
    """A Pattern space: colored tiling patterns, or uncolored ones over a base space."""

    base: BaseSpace | None = None


type Space = DeviceSpace | CieSpace | IndexedSpace | ColorantSpace | PatternSpace


def base_channels(space: BaseSpace) -> int:
    """Return the component count of a device or CIE-based space."""
    if isinstance(space, DeviceSpace):
        return DEVICE_CHANNELS[space.family]
    return space.spec.channels


def channels(space: Space) -> int:
    """Return the number of color operands of a space."""
    if isinstance(space, IndexedSpace):
        return 1
    if isinstance(space, ColorantSpace):
        return space.channels
    if isinstance(space, PatternSpace):
        return 0 if space.base is None else base_channels(space.base)
    return base_channels(space)


def family_name(space: Space) -> str:
    """Return the family name the native interpreter reports for a space."""
    if isinstance(space, DeviceSpace):
        return space.family
    if isinstance(space, CieSpace):
        return {"icc": "ICCBased", "calgray": "CalGray", "calrgb": "CalRGB", "lab": "Lab"}[
            space.spec.kind
        ]
    if isinstance(space, IndexedSpace):
        return "Indexed"
    if isinstance(space, PatternSpace):
        return "Pattern"
    return space.family


def initial_components(space: Space) -> Components:
    """Return the components of the initial color that cs and CS select."""
    if isinstance(space, ColorantSpace):
        return (_ONE,) * space.channels
    if isinstance(space, PatternSpace):
        # The initial color selects no pattern, so paints cannot use it.
        return (_ZERO,) * channels(space)
    if isinstance(space, CieSpace):
        return space.spec.clamp((_ZERO,) * space.spec.channels)
    return (_ZERO,) * channels(space)


def overprint_sensitive(space: Space) -> bool:
    """Report whether editing colors of the space can change overprint results."""
    return isinstance(space, ColorantSpace) or any(
        spec.channels == DEVICE_CHANNELS["DeviceCMYK"] for spec in cie_specs(space)
    )


def cie_specs(space: Space) -> tuple[CieSpec, ...]:
    """Return the CIE-based spaces whose conversions a color of this space uses."""
    base: Space | None = space
    if isinstance(space, IndexedSpace):
        base = space.base
    elif isinstance(space, ColorantSpace):
        base = space.alternate
    elif isinstance(space, PatternSpace):
        base = space.base
    if isinstance(base, CieSpace):
        return (base.spec,)
    if isinstance(base, DeviceSpace) and base.default is not None:
        return (base.default,)
    return ()


@dataclass(frozen=True, slots=True)
class BaseColor:
    """A color in a device or CIE-based space, after any lookup or tint transform."""

    # The device family, or the screen family of the CIE-based space that converts it.
    family: ColorFamily
    spec: CieSpec | None
    components: Components


def base_color(space: BaseSpace, components: Components) -> BaseColor:
    """Clamp a device or CIE-based color and name the space that converts it."""
    if isinstance(space, CieSpace):
        return BaseColor(space.spec.screen_family, space.spec, space.spec.clamp(components))
    clamped = tuple(clamp(item) for item in components)
    if space.default is not None:
        return BaseColor(space.default.screen_family, space.default, space.default.clamp(clamped))
    # DeviceSpace builders give DeviceCMYK a profile, so only gray and RGB remain.
    family: ColorFamily = "DeviceGray" if space.family == "DeviceGray" else "DeviceRGB"
    return BaseColor(family, None, clamped)


def lookup_entry(space: IndexedSpace, index: int) -> BaseColor:
    """Return the base color of one Indexed table entry."""
    count = base_channels(space.base)
    raw = space.lookup[index * count : (index + 1) * count]
    if isinstance(space.base, CieSpace) and space.base.spec.kind == "lab":
        bounds = space.base.spec.bounds()
        values = tuple(
            low + Decimal(byte) * (high - low) / _BYTE
            for byte, (low, high) in zip(raw, bounds, strict=True)
        )
    else:
        values = tuple(Decimal(byte) / _BYTE for byte in raw)
    return base_color(space.base, values)


def resolve_color(space: Space, components: Components) -> BaseColor | None:
    """Return the base color a color of the space shows, or None if it paints nothing."""
    if isinstance(space, IndexedSpace):
        index = min(max(components[0], _ZERO), Decimal(space.hival))
        # Viewers truncate or round a fractional index; they agree below one half.
        if index - int(index) >= Decimal("0.5"):
            raise _unsupported("Indexed color index is ambiguous")
        return lookup_entry(space, int(index))
    if isinstance(space, PatternSpace):
        # A colored pattern shows the colors of its cell, which are edited there.
        return None if space.base is None else base_color(space.base, components)
    if isinstance(space, ColorantSpace):
        if space.function is None:
            return None
        tints = [float(clamp(item)) for item in components]
        try:
            outputs = space.function(tints)
        except FunctionError as error:
            raise _unsupported(str(error)) from error
        return base_color(space.alternate, tuple(Decimal(repr(item)) for item in outputs))
    return base_color(space, components)


# Building spaces from independently parsed PDF objects.


def _resolve(value: object) -> PdfObject | None:
    return value.get_object() if isinstance(value, PdfObject) else None


def _numbers(value: object, count: int, message: str) -> tuple[float, ...]:
    resolved = _resolve(value)
    if not isinstance(resolved, ArrayObject) or len(resolved) != count:
        raise _unsupported(message)
    numbers: list[float] = []
    for item in resolved:
        number = _resolve(item)
        if not isinstance(number, (int, float)) or isinstance(number, bool):
            raise _unsupported(message)
        if not math.isfinite(float(number)):
            raise _unsupported(message)
        numbers.append(float(number))
    return tuple(numbers)


def _number(value: object, default: float, message: str) -> float:
    resolved = _resolve(value)
    if resolved is None:
        return default
    if not isinstance(resolved, (int, float)) or isinstance(resolved, bool):
        raise _unsupported(message)
    return float(resolved)


def _stream_ref(value: PdfObject, message: str) -> ObjectRef:
    if isinstance(value, IndirectObject):
        return ObjectRef(value.idnum, value.generation)
    reference = getattr(value, "indirect_reference", None)
    if isinstance(reference, IndirectObject):
        return ObjectRef(reference.idnum, reference.generation)
    raise _unsupported(message)


def _cie_dictionary(value: ArrayObject, family: str) -> DictionaryObject:
    dictionary = _resolve(value[1]) if len(value) == 2 else None  # noqa: PLR2004 - family and dictionary
    if not isinstance(dictionary, DictionaryObject):
        raise _unsupported(f"{family} has no dictionary")
    if "/BlackPoint" in dictionary and any(
        item != 0 for item in _numbers(dictionary["/BlackPoint"], 3, f"{family} BlackPoint")
    ):
        raise _unsupported(f"{family} BlackPoint is not zero")
    return dictionary


def _cie_space(value: ArrayObject, family: str) -> CieSpace:
    dictionary = _cie_dictionary(value, family)
    white = _numbers(resolved_get(dictionary, "/WhitePoint"), 3, f"{family} WhitePoint")
    if family == "/CalGray":
        gamma = _number(resolved_get(dictionary, "/Gamma"), 1.0, "CalGray Gamma")
        return CieSpace(CieSpec("calgray", 1, (*white, gamma)))
    if family == "/CalRGB":
        gammas = (
            _numbers(dictionary["/Gamma"], 3, "CalRGB Gamma")
            if "/Gamma" in dictionary
            else (1.0, 1.0, 1.0)
        )
        matrix = (
            _numbers(dictionary["/Matrix"], 9, "CalRGB Matrix")
            if "/Matrix" in dictionary
            else (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
        )
        return CieSpace(CieSpec("calrgb", 3, (*white, *gammas, *matrix)))
    bounds = (
        _numbers(dictionary["/Range"], 4, "Lab Range")
        if "/Range" in dictionary
        else (-100.0, 100.0, -100.0, 100.0)
    )
    return CieSpace(CieSpec("lab", 3, (*white, *bounds)))


def _icc_space(value: ArrayObject, decode: StreamDecoder) -> CieSpace:
    entry = value[1] if len(value) == 2 else None  # noqa: PLR2004 - family and stream
    stream = _resolve(entry)
    count = resolved_get(stream, "/N") if isinstance(stream, StreamObject) else None
    if (
        entry is None
        or not isinstance(stream, StreamObject)
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count not in _ICC_CHANNELS
    ):
        raise _unsupported("ICCBased space is not qualified")
    if "/Range" in stream and _numbers(stream["/Range"], 2 * count, "ICCBased Range") != (
        (0.0, 1.0) * count
    ):
        raise _unsupported("ICCBased Range is not the default")
    ref = _stream_ref(entry, "ICCBased profile is not an indirect stream")
    data = decode(ref)
    return CieSpace(CieSpec("icc", count, (), ref, hashlib.sha256(data).hexdigest()))


def build_base_space(
    value: PdfObject, decode: StreamDecoder, cmyk: CieSpec | None = None
) -> BaseSpace:
    """Build a device or CIE-based space; DeviceCMYK uses the document's CMYK profile."""
    resolved = _resolve(value)
    if isinstance(resolved, NameObject):
        return _device(str(resolved), cmyk)
    if not isinstance(resolved, ArrayObject) or not resolved:
        raise _unsupported("color space is not a name or array")
    family = str(_resolve(resolved[0]))
    if family == "/ICCBased":
        return _icc_space(resolved, decode)
    if family in ("/CalGray", "/CalRGB", "/Lab"):
        return _cie_space(resolved, family)
    if len(resolved) == 1:
        return _device(family, cmyk)
    raise _unsupported(f"unsupported color space {family[1:]}")


def _device(name: str, cmyk: CieSpec | None) -> DeviceSpace:
    if name == "/DeviceGray":
        return DeviceSpace("DeviceGray")
    if name == "/DeviceRGB":
        return DeviceSpace("DeviceRGB")
    if name == "/DeviceCMYK":
        if cmyk is None:
            raise SpaceError(RejectionCode.MISSING_SOURCE_PROFILE, _MISSING_CMYK)
        return DeviceSpace("DeviceCMYK", cmyk)
    raise _unsupported(f"unsupported color space {name[1:]}")


def _string_bytes(value: PdfObject | None) -> bytes | None:
    if isinstance(value, ByteStringObject):
        return bytes(value)
    if isinstance(value, TextStringObject):
        return value.original_bytes
    return None


def _indexed_space(value: ArrayObject, decode: StreamDecoder, cmyk: CieSpec | None) -> IndexedSpace:
    if len(value) != 4:  # noqa: PLR2004 - family, base, hival, and lookup
        raise _unsupported("Indexed space is invalid")
    base = build_base_space(value[1], decode, cmyk)
    hival = _resolve(value[2])
    lookup = _resolve(value[3])
    data = _string_bytes(lookup)
    if data is None and isinstance(lookup, StreamObject):
        data = decode(_stream_ref(value[3], "Indexed lookup is not an indirect stream"))
    if (
        not isinstance(hival, int)
        or isinstance(hival, bool)
        or not 0 <= hival <= _MAX_HIVAL
        or data is None
        or len(data) < (hival + 1) * base_channels(base)
    ):
        raise _unsupported("Indexed space is invalid")
    return IndexedSpace(base, hival, data)


def _colorant_names(value: PdfObject, label: str) -> list[PdfObject | None]:
    """Return the colorant names of a Separation or DeviceN space."""
    resolved = _resolve(value)
    if label == "Separation":
        names = [resolved]
    elif isinstance(resolved, ArrayObject):
        names = [_resolve(name) for name in resolved]
    else:
        names = []
    if not 1 <= len(names) <= _MAX_COLORANTS or not all(isinstance(n, NameObject) for n in names):
        raise _unsupported(f"{label} colorant names are invalid")
    return names


def _colorant_space(
    value: ArrayObject, family: str, decode: StreamDecoder, cmyk: CieSpec | None
) -> ColorantSpace:
    label: Literal["Separation", "DeviceN"] = "Separation" if family == "/Separation" else "DeviceN"
    if len(value) not in ((4,) if label == "Separation" else (4, 5)):
        raise _unsupported(f"{label} space is invalid")
    names = _colorant_names(value[1], label)
    none = [str(name) == "/None" for name in names]
    if all(none):
        # This colorant never paints, so DeviceCMYK needs no source profile.
        alternate = (
            DeviceSpace("DeviceCMYK")
            if str(_resolve(value[2])) == "/DeviceCMYK"
            else build_base_space(value[2], decode, cmyk)
        )
        return ColorantSpace(label, len(names), alternate, None)
    if any(none):
        raise _unsupported("DeviceN mixes None with other colorants")
    alternate = build_base_space(value[2], decode, cmyk)

    def read(stream: StreamObject) -> bytes:
        return decode(_stream_ref(stream, "function is not an indirect stream"))

    try:
        function = parse_function(value[3], read)
    except FunctionError as error:
        raise _unsupported(str(error)) from error
    except SpaceError as error:
        raise _unsupported(str(error)) from error
    if function.inputs != len(names) or function.outputs != base_channels(alternate):
        raise _unsupported(f"{label} tint transform has the wrong dimensions")
    return ColorantSpace(label, len(names), alternate, function)


def _pattern_space(value: ArrayObject, decode: StreamDecoder, cmyk: CieSpec | None) -> PatternSpace:
    if len(value) == 1:
        return PatternSpace()
    if len(value) != 2:  # noqa: PLR2004 - family and base
        raise _unsupported("Pattern space is invalid")
    return PatternSpace(build_base_space(value[1], decode, cmyk))


def build_space(value: PdfObject, decode: StreamDecoder, cmyk: CieSpec | None = None) -> Space:
    """Build a supported color space from an independently parsed name or array."""
    resolved = _resolve(value)
    if isinstance(resolved, NameObject) and str(resolved) == "/Pattern":
        return PatternSpace()
    if isinstance(resolved, ArrayObject) and resolved:
        family = str(_resolve(resolved[0]))
        if family == "/Pattern":
            return _pattern_space(resolved, decode, cmyk)
        if family == "/Indexed":
            return _indexed_space(resolved, decode, cmyk)
        if family in ("/Separation", "/DeviceN"):
            return _colorant_space(resolved, family, decode, cmyk)
    return build_base_space(value, decode, cmyk)


_DEFAULT_KEYS: Final[Mapping[DeviceFamily, str]] = {
    "DeviceGray": "/DefaultGray",
    "DeviceRGB": "/DefaultRGB",
    "DeviceCMYK": "/DefaultCMYK",
}


def default_space(
    resources: DictionaryObject | None,
    family: DeviceFamily,
    decode: StreamDecoder,
    cmyk: CieSpec | None = None,
) -> DeviceSpace:
    """Return a device space with the default space of the resources, if any.

    DeviceCMYK without DefaultCMYK uses the document's CMYK profile.
    """
    spaces = _resolve(resolved_get(resources, "/ColorSpace")) if resources is not None else None
    key = _DEFAULT_KEYS[family]
    if not isinstance(spaces, DictionaryObject) or key not in spaces:
        return _device(f"/{family}", cmyk)
    default = build_base_space(spaces[key], decode, cmyk)
    if isinstance(default, DeviceSpace) and default.family == family:
        return default
    if not isinstance(default, CieSpace) or default.spec.channels != DEVICE_CHANNELS[family]:
        raise _unsupported(f"{key[1:]} is not a CIE-based space of the same size")
    return DeviceSpace(family, default.spec)
