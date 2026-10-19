import hashlib
from dataclasses import dataclass

from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject, StreamObject

from nvert.services.pdf_v2.colors import ColorFamily, ColorValue, channel, quantize
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError
from nvert.services.pdf_v2.native import NativeImage, NativePage
from nvert.services.pdf_v2.operations import Background, ColorOperation, TransformPolicy
from nvert.services.pdf_v2.types import DocumentInventory, ObjectRef, ObjectRevision

_BASE_FILTERS = frozenset({"/FlateDecode", "/Fl", "/LZWDecode", "/LZW"})
_ASCII_FILTERS = frozenset({"/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx"})
_PLAIN_FILTERS = _ASCII_FILTERS | frozenset({"/RunLengthDecode", "/RL"})
_BITS_PER_SAMPLE = 8
_CHAIN_LENGTH = 2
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
    operation: ColorOperation


def _filter_parameters(name: str, raw: object) -> None:
    value = raw.get_object() if isinstance(raw, IndirectObject) else raw
    if value is None or isinstance(value, NullObject):
        return
    if not isinstance(value, DictionaryObject):
        raise ValueError("image filter parameters are invalid")
    if name in _PLAIN_FILTERS and value:
        raise ValueError("plain image filter has parameters")
    allowed = {"/Predictor", "/EarlyChange"} if name in ("/LZWDecode", "/LZW") else {"/Predictor"}
    if any(str(key) not in allowed for key in value) or value.get("/Predictor", 1) != 1:
        raise ValueError("image filter parameters are not qualified")
    if name in ("/LZWDecode", "/LZW") and value.get("/EarlyChange", 1) != 1:
        raise ValueError("LZW early change is not qualified")


def _qualified_filters(stream: StreamObject) -> None:
    raw = stream.get("/Filter")
    names = tuple(str(item) for item in raw) if isinstance(raw, ArrayObject) else (str(raw),)
    single = len(names) == 1 and names[0] in _BASE_FILTERS | _PLAIN_FILTERS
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
        _filter_parameters(name, value)


def _shape(stream: StreamObject) -> tuple[ColorFamily, int]:
    if stream.get("/Subtype") != "/Image" or stream.get("/ImageMask"):
        raise ValueError("object is not a color image")
    _qualified_filters(stream)
    family = _SIMPLE_SPACES.get(str(stream.get("/ColorSpace")))
    if family is None or stream.get("/BitsPerComponent") != _BITS_PER_SAMPLE:
        raise ValueError("image color space or bit depth is not qualified")
    if any(key in stream for key in ("/Mask", "/SMask", "/Matte", "/SMaskInData")):
        raise ValueError("image alpha or mask needs dedicated qualification")
    if "/Decode" in stream:
        raise ValueError("image Decode mapping needs dedicated qualification")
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
    return family, width * height * (1 if family == "DeviceGray" else 3)


def _samples(
    stream: StreamObject, decoder: IndependentContentDecoder, ref: ObjectRef
) -> tuple[bytes, ColorFamily]:
    """Decode an unmasked, byte-aligned image whose colors have device screen semantics."""
    family, expected = _shape(stream)
    decoded = decoder.decode_stream(ref)
    if len(decoded) != expected:
        raise ValueError("image sample count differs from its dimensions")
    return decoded, family


def recolor_samples(data: bytes, family: ColorFamily, operation: ColorOperation) -> bytes:
    """Apply one color operation to byte-aligned device image samples."""
    if isinstance(operation, Background):
        return data
    channels = 1 if family == "DeviceGray" else 3
    updated = bytearray()
    for offset in range(0, len(data), channels):
        source = ColorValue(
            family, tuple(channel(value) for value in data[offset : offset + channels])
        )
        target = operation.apply(source)
        if target.family != family:
            raise ValueError("target color cannot be represented in the image color space")
        updated.extend(quantize(value) for value in target.components)
    return bytes(updated)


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


def _recolor_use(
    image: NativeImage,
    page: NativePage,
    context: _Context,
) -> ObjectRevision | None:
    ref = ObjectRef(image.object_number, image.generation)
    resources = context.inventory.page_resources[page.page_index].bindings
    binding = next(
        (
            item.target
            for item in resources
            if item.category == "/XObject" and item.name == image.resource.decode("latin-1")
        ),
        None,
    )
    if image.invocation != 0 or binding != ref:
        raise ValueError("image use is not an isolated page resource")
    if ref in context.protected or any(invocation.protected for invocation in page.invocations):
        raise ValueError("image has a protected or shared resource role")
    if context.inventory.catalog_features.output_intents or any(
        item.category == "/ColorSpace" and item.name in ("/DefaultGray", "/DefaultRGB")
        for item in resources
    ):
        raise ValueError("image device color may be remapped by a profile")
    value = IndirectObject(ref.number, ref.generation, context.decoder.reader).get_object()
    if not isinstance(value, StreamObject):
        raise ValueError("image reference does not name a stream")
    decoded, family = _samples(value, context.decoder, ref)
    updated = recolor_samples(decoded, family, context.operation)
    if updated == decoded:
        return None
    return ObjectRevision(ref, (), hashlib.sha256(decoded).hexdigest(), updated)


def plan_images(
    source: bytes,
    inventory: DocumentInventory,
    pages: tuple[NativePage, ...],
    operation: ColorOperation,
    policy: TransformPolicy,
) -> ImageEdits:
    """Plan a conservative lossless subset of Image XObject color edits."""
    if policy.images == "skip" or isinstance(operation, Background):
        return ImageEdits((), (), 0, ())
    decoder = IndependentContentDecoder(source, inventory, policy=policy.inspection)
    protected = _mask_roles(decoder, inventory)
    protected.update(
        binding.target
        for resource in inventory.resource_streams
        for binding in resource.bindings
        if binding.category == "/XObject" and binding.target is not None
    )
    context = _Context(inventory, decoder, protected, operation)
    revised: dict[ObjectRef, ObjectRevision] = {}
    affected: set[int] = set()
    failures: list[ImageFailure] = []
    for page in pages:
        for image in page.images:
            ref = ObjectRef(image.object_number, image.generation)
            span = page.spans[image.operator_span]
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
