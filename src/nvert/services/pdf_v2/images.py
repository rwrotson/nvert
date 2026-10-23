import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    NullObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, channel, quantize
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.native import NativeImage, NativePage
from nvert.services.pdf_v2.operations import (
    Background,
    ColorOperation,
    PaintOperation,
    TransformPolicy,
)
from nvert.services.pdf_v2.pixels import color_key_preserved, map_packed, unpack_codes
from nvert.services.pdf_v2.types import (
    DocumentInventory,
    ObjectRef,
    ObjectRevision,
    ResourceBinding,
)

_BASE_FILTERS = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_ASCII_FILTERS = frozenset({"/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"})
_PLAIN_FILTERS = _ASCII_FILTERS | frozenset({"/RunLengthDecode", "/RL"})
_DCT_FILTERS = frozenset({"/DCTDecode", "/DCT"})
_BITS_PER_SAMPLE = 8
_TIFF_PREDICTOR = 2
_PNG_PREDICTORS = range(10, 16)
_MAX_SAMPLE = 255
_CHAIN_LENGTH = 2
_INDEXED_SPACE_LENGTH = 4
_SIMPLE_SPACES: dict[str, ColorFamily] = {
    "/DeviceGray": "DeviceGray",
    "/DeviceRGB": "DeviceRGB",
}


@dataclass(frozen=True, slots=True)
class ImageFailure:
    """Identify an image use that cannot be safely recolored."""

    page_index: int
    ref: ObjectRef
    offset: int
    message: str


@dataclass(frozen=True, slots=True)
class ImageEdits:
    """Collect qualified image revisions and unsupported uses."""

    revisions: tuple[ObjectRevision, ...]
    affected_pages: tuple[int, ...]
    recolored: int
    failures: tuple[ImageFailure, ...]


@dataclass(frozen=True, slots=True)
class _Context:
    inventory: DocumentInventory
    decoder: IndependentContentDecoder
    protected: set[ObjectRef]
    resource_roles: dict[ObjectRef, tuple[ObjectRef, ...]]
    image_uses: dict[ObjectRef, int]
    form_uses: dict[ObjectRef, int]
    appearance_refs: set[ObjectRef]
    operation: ColorOperation


@dataclass(frozen=True, slots=True)
class _IndexedPalette:
    family: ColorFamily
    hival: int
    lookup: bytes


@dataclass(frozen=True, slots=True)
class _PackedImage:
    bits: int
    width: int
    height: int
    palette: _IndexedPalette | None = None


def _stencil(stream: StreamObject) -> bool:
    mask = stream.get("/ImageMask")
    # pypdf's BooleanObject is truthy even when false; compare its value.
    return isinstance(mask, BooleanObject) and mask.value is True


def _sampled(stream: StreamObject) -> bool:
    """Report whether an image has no ImageMask entry or an explicit false one."""
    mask = stream.get("/ImageMask")
    return mask is None or (isinstance(mask, BooleanObject) and mask.value is False)


def _indexed_palette(raw: object, decoder: IndependentContentDecoder) -> _IndexedPalette | None:
    if (
        not isinstance(raw, ArrayObject)
        or len(raw) != _INDEXED_SPACE_LENGTH
        or str(raw[0]) != "/Indexed"
    ):
        return None
    family = _SIMPLE_SPACES.get(str(raw[1]))
    hival = raw[2]
    lookup = raw[3]
    data: bytes | None
    if isinstance(lookup, IndirectObject):
        value = lookup.get_object()
        if not isinstance(value, StreamObject):
            raise ValueError("indexed image indirect lookup must be a stream")
        data = decoder.decode_stream(ObjectRef(lookup.idnum, lookup.generation))
    else:
        data = (
            bytes(lookup)
            if isinstance(lookup, ByteStringObject)
            else lookup.original_bytes
            if isinstance(lookup, TextStringObject)
            else None
        )
    if (
        family is None
        or not isinstance(hival, int)
        or isinstance(hival, bool)
        or not 0 <= hival <= 255  # noqa: PLR2004 - the largest 8-bit index
        or data is None
        or len(data) != (hival + 1) * (1 if family == "DeviceGray" else 3)
    ):
        raise ValueError("indexed image palette is not qualified")
    return _IndexedPalette(family, hival, data)


def _integer_parameter_is(value: DictionaryObject, name: str, default: int, expected: int) -> bool:
    item = value.get(name, default)
    return isinstance(item, int) and not isinstance(item, bool) and item == expected


def _flate_parameters(
    value: DictionaryObject, width: int, channels: int, bits: int, *, lzw: bool = False
) -> None:
    allowed = {"/Predictor", "/Columns", "/Colors", "/BitsPerComponent"}
    if lzw:
        allowed.add("/EarlyChange")
    predictor = value.get("/Predictor", 1)
    if not isinstance(predictor, int) or isinstance(predictor, bool):
        raise ValueError("image predictor is not qualified")
    if predictor == 1:
        if any(
            str(key) not in ({"/Predictor", "/EarlyChange"} if lzw else {"/Predictor"})
            for key in value
        ):
            raise ValueError("image filter parameters are not qualified")
        return
    if predictor not in _PNG_PREDICTORS and not (
        bits == _BITS_PER_SAMPLE and predictor == _TIFF_PREDICTOR
    ):
        raise ValueError("image predictor is not qualified")
    if (
        any(str(key) not in allowed for key in value)
        or not _integer_parameter_is(value, "/Columns", 1, width)
        or not _integer_parameter_is(value, "/Colors", 1, channels)
        or not _integer_parameter_is(value, "/BitsPerComponent", _BITS_PER_SAMPLE, bits)
    ):
        raise ValueError("image predictor dimensions are not qualified")


def _filter_parameters(name: str, raw: object, width: int, channels: int, bits: int) -> None:
    value = raw.get_object() if isinstance(raw, IndirectObject) else raw
    if value is None or isinstance(value, NullObject):
        return
    if not isinstance(value, DictionaryObject):
        raise ValueError("image filter parameters are invalid")
    if name in _DCT_FILTERS:
        _dct_parameters(value)
        return
    if name in _PLAIN_FILTERS and value:
        raise ValueError("plain image filter has parameters")
    if name in ("/LZWDecode", "/LZW"):
        if not _integer_parameter_is(value, "/EarlyChange", 1, 1):
            raise ValueError("LZW filter parameters are not qualified")
        _flate_parameters(value, width, channels, bits, lzw=True)
        return
    if name in _BASE_FILTERS:
        _flate_parameters(value, width, channels, bits)


def _dct_parameters(value: DictionaryObject) -> None:
    if set(value) != {"/ColorTransform"} or value.get("/ColorTransform") != 0:
        raise ValueError("JPEG filter parameters are not qualified")


def _qualified_filters(
    stream: StreamObject,
    width: int,
    channels: int,
    bits: int = _BITS_PER_SAMPLE,
    *,
    jpeg_gray: bool = False,
) -> None:
    raw = stream.get("/Filter")
    if raw is None:
        if "/DecodeParms" in stream:
            raise ValueError("unfiltered image has decoder parameters")
        return
    names = tuple(str(item) for item in raw) if isinstance(raw, ArrayObject) else (str(raw),)
    single = len(names) == 1 and (
        names[0] in _BASE_FILTERS | _PLAIN_FILTERS or (jpeg_gray and names[0] in _DCT_FILTERS)
    )
    chained = (
        len(names) == _CHAIN_LENGTH and names[0] in _PLAIN_FILTERS and names[1] in _BASE_FILTERS
    )
    if not (single or chained):
        raise ValueError("image filter chain is not qualified")
    parameters = stream.get("/DecodeParms")
    if parameters is None:
        return
    values = parameters if isinstance(parameters, ArrayObject) else (parameters,)
    if len(values) != len(names):
        raise ValueError("image filter parameters do not match the chain")
    for name, value in zip(names, values, strict=True):
        _filter_parameters(name, value, width, channels, bits)


def _shape(
    stream: StreamObject, decoder: IndependentContentDecoder
) -> tuple[ColorFamily | _IndexedPalette | _PackedImage, int]:
    if stream.get("/Subtype") != "/Image" or not _sampled(stream):
        raise ValueError("object is not a color image")
    space = stream.get("/ColorSpace")
    family = (
        _indexed_palette(space, decoder)
        if isinstance(space, ArrayObject)
        else _SIMPLE_SPACES.get(str(space))
    )
    bits = stream.get("/BitsPerComponent")
    if (
        family is None
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, 8)
    ):
        raise ValueError("image color space or bit depth is not qualified")
    if any(key in stream for key in ("/Matte", "/SMaskInData")):
        raise ValueError("image alpha or mask needs dedicated qualification")
    if any(key in stream for key in ("/Alternates", "/OPI")):
        raise ValueError("image has alternate or proxy versions")
    width, height = stream.get("/Width"), stream.get("/Height")
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
    ):
        raise ValueError("image dimensions are invalid")
    channels = 1 if isinstance(family, _IndexedPalette) or family == "DeviceGray" else 3
    if bits != _BITS_PER_SAMPLE:
        if family != "DeviceGray" and not isinstance(family, _IndexedPalette):
            raise ValueError("packed image color space is not qualified")
        _qualified_filters(stream, width, 1, bits)
        palette = family if isinstance(family, _IndexedPalette) else None
        return _PackedImage(bits, width, height, palette), ((width * bits + 7) // 8) * height
    _qualified_filters(stream, width, channels, jpeg_gray=family == "DeviceGray")
    return family, width * height * channels


def _decode_map(
    stream: StreamObject, *, indexed: bool, channels: int, max_index: int = _MAX_SAMPLE
) -> tuple[bool, ...]:
    if "/Decode" not in stream:
        return ()
    raw = stream.raw_get("/Decode")
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise ValueError("image Decode mapping is not qualified")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in raw):
        raise ValueError("image Decode mapping has invalid bounds")
    if indexed:
        if tuple(raw) != (0, max_index):
            raise ValueError("indexed image Decode mapping is not qualified")
        return ()
    pairs = tuple((raw[index], raw[index + 1]) for index in range(0, len(raw), 2))
    if any(pair not in ((0, 1), (1, 0)) for pair in pairs):
        raise ValueError("image Decode mapping is not qualified")
    return tuple(pair == (1, 0) for pair in pairs)


def _soft_mask_decode(mask: StreamObject) -> None:
    try:
        _decode_map(mask, indexed=False, channels=1)
    except ValueError as error:
        raise ValueError("image soft mask Decode mapping is not qualified") from error


def _soft_mask(stream: StreamObject, decoder: IndependentContentDecoder, pixels: int) -> None:
    if "/SMask" not in stream:
        return
    raw = stream.raw_get("/SMask")
    if not isinstance(raw, IndirectObject):
        raise ValueError("image soft mask must be indirect")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise ValueError("image soft mask is not a stream")
    width = mask.get("/Width")
    if not isinstance(width, int) or isinstance(width, bool):
        raise ValueError("image soft mask width is invalid")
    height = mask.get("/Height")
    if not isinstance(height, int) or isinstance(height, bool):
        raise ValueError("image soft mask height is invalid")
    bits = mask.get("/BitsPerComponent")
    if (
        mask.get("/Subtype") != "/Image"
        or not _sampled(mask)
        or mask.get("/ColorSpace") != "/DeviceGray"
        or not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in (1, 2, 4, _BITS_PER_SAMPLE, 16)
        or mask.get("/Width") != stream.get("/Width")
        or height != stream.get("/Height")
        or any(key in mask for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData"))
    ):
        raise ValueError("image soft mask format is not qualified")
    _soft_mask_decode(mask)
    _qualified_filters(mask, width, 1, bits)
    decoded = decoder.decode_stream(ObjectRef(raw.idnum, raw.generation))
    if width * height != pixels or len(decoded) != ((width * bits + 7) // 8) * height:
        raise ValueError("image soft mask sample count differs from its dimensions")


def _explicit_mask(stream: StreamObject, decoder: IndependentContentDecoder, pixels: int) -> None:
    if "/Mask" not in stream:
        return
    raw = stream.raw_get("/Mask")
    if isinstance(raw, ArrayObject):
        return
    if "/SMask" in stream or not isinstance(raw, IndirectObject):
        raise ValueError("image has conflicting or invalid mask definitions")
    mask = raw.get_object()
    if not isinstance(mask, StreamObject):
        raise ValueError("image explicit mask is not a stream")
    marker = mask.get("/ImageMask")
    width, height = mask.get("/Width"), mask.get("/Height")
    if (
        mask.get("/Subtype") != "/Image"
        or not isinstance(marker, BooleanObject)
        or not marker.value
        or not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width != stream.get("/Width")
        or height != stream.get("/Height")
        or any(
            key in mask
            for key in (
                "/ColorSpace",
                "/BitsPerComponent",
                "/Mask",
                "/SMask",
                "/Matte",
                "/SMaskInData",
                "/Alternates",
                "/OPI",
            )
        )
    ):
        raise ValueError("image explicit mask format is not qualified")
    _decode_map(mask, indexed=False, channels=1)
    _qualified_filters(mask, width, 1, 1)
    decoded = decoder.decode_stream(ObjectRef(raw.idnum, raw.generation))
    if width * height != pixels or len(decoded) != ((width + 7) // 8) * height:
        raise ValueError("image explicit mask sample count differs")


def _samples(
    stream: StreamObject, decoder: IndependentContentDecoder, ref: ObjectRef
) -> tuple[bytes, ColorFamily | _IndexedPalette | _PackedImage, tuple[bool, ...]]:
    """Decode a qualified image whose colors have device screen semantics."""
    family, expected = _shape(stream, decoder)
    channels = 3 if family == "DeviceRGB" else 1
    indexed = (
        family.palette is not None
        if isinstance(family, _PackedImage)
        else isinstance(family, _IndexedPalette)
    )
    max_index = (1 << family.bits) - 1 if isinstance(family, _PackedImage) else _MAX_SAMPLE
    reversals = _decode_map(stream, indexed=indexed, channels=channels, max_index=max_index)
    pixels = (
        family.width * family.height if isinstance(family, _PackedImage) else expected // channels
    )
    _soft_mask(stream, decoder, pixels)
    _explicit_mask(stream, decoder, pixels)
    decoded = decoder.decode_stream(ref)
    if len(decoded) != expected:
        raise ValueError("image sample count differs from its dimensions")
    return decoded, family, reversals


def recolor_packed_gray(
    data: bytes,
    bits: int,
    width: int,
    operation: ColorOperation,
    reversals: tuple[bool, ...] = (),
) -> bytes:
    """Apply one color operation to packed DeviceGray samples at their bit depth."""
    step = _MAX_SAMPLE // ((1 << bits) - 1)

    def replace(code: int) -> int:
        target = recolor_samples(bytes((code * step,)), "DeviceGray", operation, reversals)[0]
        if target % step:
            raise ValueError("target color cannot be represented at image bit depth")
        return target // step

    return map_packed(data, bits, width, replace)


def _recolor_packed(
    data: bytes, shape: _PackedImage, operation: ColorOperation, reversals: tuple[bool, ...]
) -> bytes:
    palette = shape.palette
    if palette is None:
        return recolor_packed_gray(data, shape.bits, shape.width, operation, reversals)
    max_code = (1 << shape.bits) - 1

    def replace(code: int) -> int:
        target = _recolor_indices(bytes((code,)), palette, operation)[0]
        if target > max_code:
            raise ValueError("target palette index exceeds image bit depth")
        return target

    return map_packed(data, shape.bits, shape.width, replace)


def _recolor_sample(
    sample: bytes, family: ColorFamily, operation: PaintOperation, flags: tuple[bool, ...]
) -> bytes:
    source = ColorValue(
        family,
        tuple(
            channel(_MAX_SAMPLE - value if flags[index] else value)
            for index, value in enumerate(sample)
        ),
    )
    target = operation.apply(source)
    if target.family != family:
        raise ValueError("target color cannot be represented in the image color space")
    return bytes(
        _MAX_SAMPLE - quantize(value) if flags[index] else quantize(value)
        for index, value in enumerate(target.components)
    )


def recolor_samples(
    data: bytes, family: ColorFamily, operation: ColorOperation, reversals: tuple[bool, ...] = ()
) -> bytes:
    """Apply one color operation to byte-aligned device image samples."""
    if isinstance(operation, Background):
        return data
    channels = 1 if family == "DeviceGray" else 3
    flags = reversals or (False,) * channels
    if channels == 1:
        # Each distinct gray level maps once; translate applies the table to every sample.
        table = bytearray(range(256))
        for value in set(data):
            table[value] = _recolor_sample(bytes((value,)), family, operation, flags)[0]
        return data.translate(table)
    targets: dict[bytes, bytes] = {}
    updated = bytearray()
    for offset in range(0, len(data), channels):
        sample = data[offset : offset + channels]
        target = targets.get(sample)
        if target is None:
            target = targets[sample] = _recolor_sample(sample, family, operation, flags)
        updated += target
    return bytes(updated)


def _recolor_indices(data: bytes, palette: _IndexedPalette, operation: ColorOperation) -> bytes:
    channels = 1 if palette.family == "DeviceGray" else 3
    entries = tuple(
        palette.lookup[offset : offset + channels]
        for offset in range(0, len(palette.lookup), channels)
    )
    replacements: dict[int, int] = {}
    for index in set(data):
        if index > palette.hival:
            raise ValueError("indexed image sample exceeds the palette")
        target = recolor_samples(entries[index], palette.family, operation)
        try:
            replacements[index] = entries.index(target)
        except ValueError as error:
            raise ValueError("indexed image palette lacks a target color") from error
    return bytes(replacements[index] for index in data)


def _color_key_ranges(
    stream: StreamObject, channels: int, max_code: int = _MAX_SAMPLE
) -> tuple[tuple[int, int], ...] | None:
    if "/Mask" not in stream:
        return None
    if "/SMask" in stream:
        raise ValueError("image has conflicting mask definitions")
    raw = stream.raw_get("/Mask")
    if isinstance(raw, IndirectObject):
        return None
    if not isinstance(raw, ArrayObject) or len(raw) != channels * 2:
        raise ValueError("image color key mask is not qualified")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= max_code
        for value in raw
    ):
        raise ValueError("image color key mask has invalid bounds")
    ranges = tuple((int(raw[index]), int(raw[index + 1])) for index in range(0, len(raw), 2))
    if any(low > high for low, high in ranges):
        raise ValueError("image color key mask has reversed bounds")
    return ranges


def _preserve_color_key(
    stream: StreamObject,
    before: bytes,
    after: bytes,
    channels: int,
    shape: _PackedImage | None = None,
) -> None:
    if shape is None:
        ranges = _color_key_ranges(stream, channels)
        samples: tuple[Sequence[int], Sequence[int]] = (before, after)
    else:
        ranges = _color_key_ranges(stream, 1, (1 << shape.bits) - 1)
        samples = (
            unpack_codes(before, shape.bits, shape.width),
            unpack_codes(after, shape.bits, shape.width),
        )
    if ranges is not None and not color_key_preserved(*samples, channels, ranges):
        raise ValueError("image color key transparency would change")


def _mask_roles(decoder: IndependentContentDecoder, inventory: DocumentInventory) -> set[ObjectRef]:
    roles: set[ObjectRef] = set()
    for ref in inventory.reachable_refs:
        value = IndirectObject(ref.number, ref.generation, decoder.reader).get_object()
        if not isinstance(value, StreamObject):
            continue
        for key in ("/Mask", "/SMask"):
            mask = value.raw_get(key) if key in value else None
            if isinstance(mask, IndirectObject):
                roles.add(ObjectRef(mask.idnum, mask.generation))
    return roles


def _updated_image_samples(
    stream: StreamObject,
    decoded: bytes,
    family: ColorFamily | _IndexedPalette | _PackedImage,
    operation: ColorOperation,
    reversals: tuple[bool, ...],
) -> bytes:
    if isinstance(family, _PackedImage):
        updated = _recolor_packed(decoded, family, operation, reversals)
        _preserve_color_key(stream, decoded, updated, 1, family)
        return updated
    if isinstance(family, _IndexedPalette):
        updated = _recolor_indices(decoded, family, operation)
    else:
        updated = recolor_samples(decoded, family, operation, reversals)
    channels = 1 if isinstance(family, _IndexedPalette) or family == "DeviceGray" else 3
    _preserve_color_key(stream, decoded, updated, channels)
    return updated


def _scope_resources(
    image: NativeImage, page: NativePage, ref: ObjectRef, context: _Context
) -> tuple[ResourceBinding, ...]:
    if not image.invocation:
        if ref in context.resource_roles:
            raise ValueError("image use is not an isolated resource")
        return context.inventory.page_resources[page.page_index].bindings
    owner = page.invocations[image.invocation]
    owner_ref = ObjectRef(owner.object_number, owner.generation)
    scope = next(
        (item for item in context.inventory.resource_streams if item.stream == owner_ref),
        None,
    )
    if (
        owner.kind != "form"
        or owner.parent != 0
        or owner.protected
        or scope is None
        or scope.kind != "form"
        or not scope.resources_present
        or context.resource_roles.get(ref) != (owner_ref,)
        or context.image_uses.get(ref) != 1
        or context.form_uses.get(owner_ref) != 1
        or owner_ref in context.appearance_refs
    ):
        raise ValueError("image in a shared or protected Form is unsupported")
    return scope.bindings


def _recolor_use(
    image: NativeImage,
    page: NativePage,
    context: _Context,
) -> ObjectRevision | None:
    ref = ObjectRef(image.object_number, image.generation)
    page_resources = context.inventory.page_resources[page.page_index].bindings
    resources = _scope_resources(image, page, ref, context)
    binding = next(
        (
            item.target
            for item in resources
            if item.category == "/XObject" and item.name == image.resource.decode("latin-1")
        ),
        None,
    )
    if binding != ref:
        raise ValueError("image use is not an isolated resource")
    if ref in context.protected or any(invocation.protected for invocation in page.invocations):
        raise ValueError("image has a protected or shared resource role")
    if context.inventory.catalog_features.output_intents or any(
        item.category == "/ColorSpace" and item.name in ("/DefaultGray", "/DefaultRGB")
        for item in (*page_resources, *resources)
    ):
        raise ValueError("image device color may be remapped by a profile")
    value = IndirectObject(ref.number, ref.generation, context.decoder.reader).get_object()
    if not isinstance(value, StreamObject):
        raise ValueError("image reference does not name a stream")
    if _stencil(value):
        # A stencil mask paints the current fill color, which content edits already handle.
        return None
    decoded, family, reversals = _samples(value, context.decoder, ref)
    updated = _updated_image_samples(value, decoded, family, context.operation, reversals)
    if updated == decoded:
        return None
    return ObjectRevision(ref, (), hashlib.sha256(decoded).hexdigest(), updated)


def _image_context(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
) -> _Context:
    roles: dict[ObjectRef, list[ObjectRef]] = defaultdict(list)
    for resource in inventory.resource_streams:
        for binding in resource.bindings:
            if binding.category == "/XObject" and binding.target is not None:
                roles[binding.target].append(resource.stream)
    image_uses: dict[ObjectRef, int] = defaultdict(int)
    form_uses: dict[ObjectRef, int] = defaultdict(int)
    for page in pages:
        for image in page.images:
            if image.object_number:
                image_uses[ObjectRef(image.object_number, image.generation)] += 1
        for invocation in page.invocations[1:]:
            form_uses[ObjectRef(invocation.object_number, invocation.generation)] += 1
    appearance_refs = {
        use.stream
        for page in inventory.page_annotations
        for annotation in page.annotations
        for use in annotation.appearances
    }
    return _Context(
        inventory,
        decoder,
        _mask_roles(decoder, inventory),
        {ref: tuple(owners) for ref, owners in roles.items()},
        image_uses,
        form_uses,
        appearance_refs,
        operation,
    )


def plan_images(
    decoder: IndependentContentDecoder,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> ImageEdits:
    """Plan a conservative lossless subset of Image XObject color edits."""
    if (
        policy.images == "skip"
        or isinstance(operation, Background)
        or not any(image.object_number for page in pages for image in page.images)
    ):
        return ImageEdits((), (), 0, ())
    context = _image_context(decoder, inventory, pages, operation)
    revised: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[ImageFailure] = []
    for page in pages:
        for image in page.images:
            span = page.spans[image.operator_span]
            if image.object_number == 0:
                continue
            ref = ObjectRef(image.object_number, image.generation)
            try:
                revision = _recolor_use(image, page, context)
            except (InspectionError, ValueError) as error:
                failures.append(ImageFailure(page.page_index, ref, span.offset, str(error)))
                continue
            if revision is not None:
                revised[ref] = revision
                affected.add(page.page_index)
    return ImageEdits(
        tuple(
            revised[ref] for ref in sorted(revised, key=lambda item: (item.number, item.generation))
        ),
        tuple(sorted(affected)),
        len(revised),
        tuple(failures),
    )
