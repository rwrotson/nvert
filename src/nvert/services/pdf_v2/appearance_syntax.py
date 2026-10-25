import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from pypdf.generic import (
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, parse_number
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.types import AnnotationInventory, DocumentInventory, ObjectRef

_MIN_PAINT_TOKENS = 8
_MAX_APPEARANCE_PAINTS = 16
_MAX_PATH_SEGMENTS = 16
_RECTANGLE_TOKENS = 5
_MIN_CONTOUR_TOKENS = 6
_LINE_TOKENS = 3
_CURVE_TOKENS = 7
_FILL_PAINTS = frozenset({b"f", b"f*"})
_STROKE_PAINTS = frozenset({b"S", b"s"})
_PAINTS = _FILL_PAINTS | _STROKE_PAINTS
_DA_LIMIT = 4096
_DA_WHITESPACE = b"\x00\t\n\f\r "
_FONT_NAME = re.compile(rb"/[A-Za-z0-9_.+#-]+\Z")
_FONT_OPCODE_INDEX = 2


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


@dataclass(frozen=True, slots=True)
class AppearanceRoles:
    """Record appearance sharing and device color remapping."""

    use_counts: Mapping[ObjectRef, int]
    protected: frozenset[ObjectRef]
    remapped: bool


@dataclass(frozen=True, slots=True)
class AppearancePaint:
    """Represent one device color followed by one simple path paint."""

    color: ColorValue
    geometry: tuple[bytes, ...]
    paint: bytes

    def render(self, color: ColorValue) -> bytes:
        """Write the same path and paint with the requested color."""
        operator = b"g" if color.family == "DeviceGray" else b"rg"
        if self.paint in _STROKE_PAINTS:
            operator = operator.upper()
        tokens = (color.operands(), operator, *self.geometry, self.paint)
        return b" ".join(tokens)


@dataclass(frozen=True, slots=True)
class AppearanceProgram:
    """Represent a bounded sequence of independent simple path paints."""

    paints: tuple[AppearancePaint, ...]
    wrapped: bool

    def render(self, colors: tuple[ColorValue, ...]) -> bytes:
        """Write each path with its requested color."""
        if len(colors) != len(self.paints):
            raise ValueError("appearance color count differs from paint count")
        tokens = tuple(
            paint.render(color) for paint, color in zip(self.paints, colors, strict=True)
        )
        return b" ".join((b"q", *tokens, b"Q") if self.wrapped else tokens)


def _rectangles(tokens: list[bytes]) -> None:
    offset = 0
    segments = 0
    while offset + _RECTANGLE_TOKENS <= len(tokens) and tokens[offset + 4] == b"re":
        for item in tokens[offset : offset + 4]:
            parse_number(item)
        offset += _RECTANGLE_TOKENS
        segments += 1
    if offset != len(tokens) or segments > _MAX_PATH_SEGMENTS:
        raise ValueError("appearance has unsupported rectangle geometry")


def _segment_size(tokens: list[bytes], offset: int) -> int:
    if offset + _LINE_TOKENS <= len(tokens) and tokens[offset + 2] == b"l":
        return _LINE_TOKENS
    if offset + _CURVE_TOKENS <= len(tokens) and tokens[offset + 6] == b"c":
        return _CURVE_TOKENS
    raise ValueError("appearance has unsupported path segment")


def _contour(tokens: list[bytes]) -> None:
    if len(tokens) < _MIN_CONTOUR_TOKENS or tokens[2] != b"m":
        raise ValueError("appearance has unsupported path geometry")
    parse_number(tokens[0])
    parse_number(tokens[1])
    offset = _LINE_TOKENS
    segments = 0
    while offset < len(tokens) and tokens[offset] != b"h":
        size = _segment_size(tokens, offset)
        for item in tokens[offset : offset + size - 1]:
            parse_number(item)
        offset += size
        segments += 1
    if offset < len(tokens):
        if offset + 1 != len(tokens):
            raise ValueError("appearance has unsupported path closure")
        offset += 1
    if offset != len(tokens) or not segments:
        raise ValueError("appearance has unsupported path geometry")
    if segments > _MAX_PATH_SEGMENTS:
        raise ValueError("appearance has too many path segments")


def _path_geometry(tokens: list[bytes]) -> tuple[bytes, ...]:
    if not tokens:
        raise ValueError("appearance path has no geometry")
    if len(tokens) >= _RECTANGLE_TOKENS and tokens[4] == b"re":
        _rectangles(tokens)
    else:
        _contour(tokens)
    return tuple(tokens)


def _parse_paint(tokens: list[bytes]) -> AppearancePaint:
    if len(tokens) < _MIN_PAINT_TOKENS:
        raise ValueError("appearance is not a qualified path paint")
    channels = 1 if tokens[1] in (b"g", b"G") else 3
    operator = tokens[channels]
    paint = tokens[-1]
    if paint not in _PAINTS:
        raise ValueError("appearance has unsupported paint instructions")
    expected_operator = (
        (b"G" if channels == 1 else b"RG")
        if paint in _STROKE_PAINTS
        else (b"g" if channels == 1 else b"rg")
    )
    if operator != expected_operator:
        raise ValueError("appearance has unsupported paint instructions")
    try:
        components = tuple(parse_number(item) for item in tokens[:channels])
        geometry = _path_geometry(tokens[channels + 1 : -1])
    except ValueError as error:
        raise ValueError("appearance has invalid numeric operands") from error
    if paint in _FILL_PAINTS and b"re" not in geometry and geometry[-1] != b"h":
        raise ValueError("appearance has an open filled path")
    if any(not 0 <= item <= 1 for item in components):
        raise ValueError("appearance color is outside [0, 1]")
    family: ColorFamily = "DeviceGray" if channels == 1 else "DeviceRGB"
    return AppearancePaint(ColorValue(family, components), geometry, paint)


def parse_appearance(data: bytes) -> AppearanceProgram:
    """Parse up to sixteen canonical independent device path paints."""
    tokens = data.split(b" ")
    if data != b" ".join(tokens) or b"" in tokens:
        raise ValueError("appearance is not a canonical path paint")
    wrapped = tokens[0] == b"q" and tokens[-1] == b"Q"
    if wrapped:
        tokens = tokens[1:-1]
    paints = []
    start = 0
    for index, token in enumerate(tokens):
        if token not in _PAINTS:
            continue
        paints.append(_parse_paint(tokens[start : index + 1]))
        if len(paints) > _MAX_APPEARANCE_PAINTS:
            raise ValueError("appearance has too many path paints")
        start = index + 1
    if not paints or start != len(tokens):
        raise ValueError("appearance has unsupported paint instructions")
    return AppearanceProgram(tuple(paints), wrapped)


def appearance_ref_roles(inventory: DocumentInventory) -> AppearanceRoles:
    """Count appearance uses and identify streams used by other surfaces."""
    use_counts = Counter(
        use.stream
        for page in inventory.page_annotations
        for annotation in page.annotations
        for use in annotation.appearances
    )
    protected = {ref for contents in inventory.page_contents for ref in contents.streams}
    protected.update(inventory.glyph_streams)
    protected.update(
        binding.target
        for resources in inventory.page_resources
        for binding in resources.bindings
        if binding.target is not None
    )
    protected.update(
        binding.target
        for resources in inventory.resource_streams
        for binding in resources.bindings
        if binding.target is not None
    )
    remapped = inventory.catalog_features.output_intents or any(
        binding.category == "/ColorSpace" and binding.name in ("/DefaultGray", "/DefaultRGB")
        for resources in inventory.page_resources
        for binding in resources.bindings
    )
    return AppearanceRoles(use_counts, frozenset(protected), remapped)


def qualified_appearance(
    decoder: IndependentContentDecoder,
    annotation: AnnotationInventory,
    stream_ref: ObjectRef,
    roles: AppearanceRoles,
) -> AppearanceProgram:
    """Validate one static annotation appearance and parse its paint."""
    kinds = tuple(sorted({use.kind for use in annotation.appearances}))
    normal_states = tuple(use.state for use in annotation.appearances if use.kind == "/N")
    state_maps = any(use.state is not None for use in annotation.appearances)
    if (
        annotation.subtype not in ("/Link", "/Square", "/Circle", "/Widget")
        or "/N" not in kinds
        or annotation.appearance_entries != kinds
        or not any(use.stream == stream_ref for use in annotation.appearances)
        or set(annotation.color_entries)
        - ({"/C"} if annotation.subtype == "/Link" else {"/C", "/IC"})
        or (
            state_maps
            and (
                annotation.appearance_state not in normal_states
                or any(use.state is None for use in annotation.appearances)
                or any(
                    tuple(use.state for use in annotation.appearances if use.kind == kind)
                    != normal_states
                    for kind in kinds
                )
            )
        )
        or (
            not state_maps
            and (
                annotation.appearance_state is not None or len(annotation.appearances) != len(kinds)
            )
        )
    ):
        raise ValueError("appearance is not a static annotation state stream")
    if roles.use_counts[stream_ref] != 1 or stream_ref in roles.protected:
        raise ValueError("appearance stream is shared with another use")
    if roles.remapped:
        raise ValueError("appearance device color may be remapped by a profile")
    node = IndirectObject(
        annotation.ref.number, annotation.ref.generation, decoder.reader
    ).get_object()
    stream = IndirectObject(stream_ref.number, stream_ref.generation, decoder.reader).get_object()
    action = node.get("/A") if isinstance(node, DictionaryObject) else None
    if (
        not isinstance(node, DictionaryObject)
        or "/AA" in node
        or ("/AS" in node) != state_maps
        or "/OC" in node
        or (isinstance(action, DictionaryObject) and action.get("/S") == "/JavaScript")
        or not isinstance(stream, StreamObject)
        or stream.get("/Subtype") != "/Form"
        or any(key in stream for key in ("/Resources", "/Group", "/Matrix", "/OC"))
    ):
        raise ValueError("appearance has dynamic or unsupported resources")
    if annotation.subtype == "/Widget" and (
        node.get("/FT") != "/Btn"
        or any(key in node for key in ("/Parent", "/MK", "/DA", "/BS", "/Border", "/A"))
        or (state_maps and node.get("/V") != node.get("/AS"))
        or (not state_maps and "/V" in node)
    ):
        raise ValueError("widget appearance is not a static button")
    return parse_appearance(decoder.decode_stream(stream_ref))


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


def parse_default_appearance(value: object) -> DefaultAppearance:
    """Parse a default appearance with one font and one device fill color."""
    raw = _appearance_bytes(value)
    if len(raw) > _DA_LIMIT:
        raise ValueError("default appearance exceeds the supported length")
    tokens = re.split(rb"[\x00\t\n\f\r ]+", raw.strip(_DA_WHITESPACE))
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
    if _FONT_NAME.fullmatch(font[0]) is None:
        raise ValueError("default appearance font name is unsupported")
    try:
        font_size = parse_number(font[1])
        if font_size < 0:
            raise ValueError("negative font size")
    except ValueError as error:
        raise ValueError("default appearance has invalid operands") from error
    return DefaultAppearance(
        font[0], font[1], _default_fill(fill), font_index != _FONT_OPCODE_INDEX
    )
