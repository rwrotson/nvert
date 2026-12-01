from dataclasses import dataclass, field, fields
from decimal import Decimal
from typing import Final, Literal

INVENTORY_SCHEMA_VERSION: Final[int] = 14
# Measured on 248 MiB inputs: peak RSS about 5x the input, under 5 s (agents/plans/pdf-v2-plan.md).
_DEFAULT_PDF_BYTES: Final[int] = 256 * 1024 * 1024
# The diagnostic probe appends a PDF comment line, which cannot change page rendering.
DIAGNOSTIC_COMMENT: Final[bytes] = b"\n% nvert preservation probe\n"


@dataclass(frozen=True, slots=True)
class ObjectRef:
    """Identify an indirect PDF object without discarding its generation."""

    number: int
    generation: int


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """Locate original decoded bytes within one content stream."""

    stream: ObjectRef
    offset: int
    length: int
    role: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ContentPatch:
    """Replace one verified decoded content span with exact bytes."""

    source: SourceSpan
    replacement: bytes


@dataclass(frozen=True, slots=True)
class ContentRevision:
    """Describe one verified page-content stream revision."""

    stream: ObjectRef
    decoded_sha256: str
    patches: tuple[ContentPatch, ...]


@dataclass(frozen=True, slots=True)
class ObjectRevision:
    """Replace selected dictionary entries and optionally decoded stream bytes."""

    ref: ObjectRef
    entries: tuple[tuple[str, bytes], ...]
    decoded_sha256: str | None = None
    decoded: bytes | None = None


@dataclass(frozen=True, slots=True)
class StreamClone:
    """Copy a content stream to a new object, optionally patched and with other resources."""

    source: ObjectRef
    new: ObjectRef
    decoded_sha256: str
    patches: tuple[ContentPatch, ...]
    # Replaces the source's /Resources entry when set.
    resources: ObjectRef | None


@dataclass(frozen=True, slots=True)
class ResourceCopy:
    """Copy an owner's effective resources to a new dictionary with rebound XObject names."""

    new: ObjectRef
    # A page, whose resources may be inherited, or a Form stream with its own resources.
    owner: ObjectRef
    bindings: tuple[tuple[str, ObjectRef], ...]
    shadings: tuple[tuple[str, bytes], ...] = ()


@dataclass(frozen=True, slots=True)
class ResourceUpdate:
    """Point one page's /Resources entry at a resource copy."""

    page: ObjectRef
    resources: ObjectRef


@dataclass(frozen=True, slots=True)
class ResourceIsolation:
    """Route selected invocations to new objects without changing other uses."""

    clones: tuple[StreamClone, ...] = ()
    copies: tuple[ResourceCopy, ...] = ()
    updates: tuple[ResourceUpdate, ...] = ()

    @property
    def empty(self) -> bool:
        """Report whether the isolation adds or changes no object."""
        return not (self.clones or self.copies or self.updates)

    @property
    def new_refs(self) -> tuple[ObjectRef, ...]:
        """Return every object the isolation adds, in allocation order."""
        refs = [item.new for item in self.clones] + [item.new for item in self.copies]
        return tuple(sorted(refs, key=lambda ref: (ref.number, ref.generation)))


@dataclass(frozen=True, slots=True)
class PageCanvas:
    """Add a new first content stream that paints a page's background fill."""

    page: ObjectRef
    stream: ObjectRef
    content: bytes


@dataclass(frozen=True, slots=True)
class InspectionPolicy:
    """Bound the input size and processing work accepted by PDF services."""

    max_input_bytes: int = _DEFAULT_PDF_BYTES
    max_pages: int = 2_000
    max_reachable_objects: int = 100_000
    max_page_content_bytes: int = 4 * 1024 * 1024
    decode_work_factor: int = 4
    max_page_streams: int = 64
    max_lzw_clear_codes: int = 1_024
    max_output_bytes: int = _DEFAULT_PDF_BYTES
    # qpdf looks for startxref only in a file's last kilobyte, which bounds bytes after %%EOF.
    max_trailing_bytes: int = 1_024
    # User or owner password for an encrypted input; the empty password opens most books.
    password: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if type(self.password) is not str:
            raise ValueError("policy password must be a string")
        for item in fields(self):
            if item.name == "password":
                continue
            value = getattr(self, item.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"policy limit must be a positive integer: {item.name}")

    @property
    def decode_work_bytes(self) -> int:
        """Return the encoded and intermediate byte budget for one page decode."""
        return self.max_page_content_bytes * self.decode_work_factor


@dataclass(frozen=True, slots=True)
class CatalogFeatures:
    """Record PDF catalog entries relevant to preservation planning."""

    output_intents: bool
    optional_content: bool
    structure_tree: bool
    acroform: bool
    metadata: bool


@dataclass(frozen=True, slots=True)
class ResourceBinding:
    """Identify a named resource and its indirect target when present."""

    category: str
    name: str
    target: ObjectRef | None


@dataclass(frozen=True, slots=True)
class PageResources:
    """Identify the effective resource dictionary and its page-tree owner."""

    page: ObjectRef
    owner: ObjectRef | None
    dictionary: ObjectRef | None
    categories: tuple[str, ...]
    bindings: tuple[ResourceBinding, ...]


@dataclass(frozen=True, slots=True)
class ResourceStream:
    """Record resources owned by a reachable Form or tiling pattern stream."""

    stream: ObjectRef
    kind: Literal["form", "tiling_pattern"]
    resources_present: bool
    dictionary: ObjectRef | None
    categories: tuple[str, ...]
    bindings: tuple[ResourceBinding, ...]
    # The stream dictionary has /StructParent or /StructParents.
    struct_parent: bool


# A normalized rectangle (x0, y0, x1, y1) in default user space with exact coordinates.
type Box = tuple[Decimal, Decimal, Decimal, Decimal]


@dataclass(frozen=True, slots=True)
class PageGroup:
    """Record the compositing properties of a page transparency group."""

    # The group color space name or color space array family, or None when it is neither.
    space: str | None
    space_present: bool
    knockout: bool
    # The /N of an ICCBased group space, otherwise None.
    components: int | None = None


@dataclass(frozen=True, slots=True)
class PageGeometry:
    """Record a page's effective boxes, rotation, user unit, and transparency group."""

    media_box: Box
    # The CropBox clipped to the MediaBox: the region a viewer shows.
    crop_box: Box
    rotate: int
    user_unit: Decimal
    group: PageGroup | None


@dataclass(frozen=True, slots=True)
class PageContents:
    """Preserve the form and ordered stream references of page contents."""

    page: ObjectRef
    form: Literal["absent", "stream", "array"]
    array: ObjectRef | None
    streams: tuple[ObjectRef, ...]


@dataclass(frozen=True, slots=True)
class AppearanceUse:
    """Identify one annotation appearance stream and its named state."""

    kind: str
    state: str | None
    stream: ObjectRef


@dataclass(frozen=True, slots=True)
class AnnotationInventory:
    """Record an annotation's identity and color-related entry names."""

    ref: ObjectRef
    subtype: str | None
    appearance_entries: tuple[str, ...]
    appearance_state: str | None
    appearances: tuple[AppearanceUse, ...]
    color_entries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PageAnnotations:
    """Preserve a page's annotation array identity and order."""

    page: ObjectRef
    array: ObjectRef | None
    annotations: tuple[AnnotationInventory, ...]


@dataclass(frozen=True, slots=True)
class SignatureInventory:
    """Summarize embedded signatures, which no longer cover a published revision."""

    count: int
    # The /P permission of a DocMDP certification signature, or None without one.
    docmdp_permission: int | None
    # A signature field carries a FieldMDP /Lock dictionary.
    locked_fields: bool


@dataclass(frozen=True, slots=True)
class EncryptionInventory:
    """Describe a qualified standard-security encryption opened with the policy password."""

    method: Literal["RC4", "AESV2", "AESV3"]
    revision: int


@dataclass(frozen=True, slots=True)
class DocumentInventory:
    """Summarize structural facts agreed by independent PDF parsers."""

    schema_version: int
    input_sha256: str
    input_bytes: int
    header_version: str
    effective_version: str
    page_count: int
    page_refs: tuple[ObjectRef, ...]
    page_resources: tuple[PageResources, ...]
    resource_streams: tuple[ResourceStream, ...]
    # Glyph description streams of reachable Type 3 fonts.
    glyph_streams: tuple[ObjectRef, ...]
    page_contents: tuple[PageContents, ...]
    # None for a page whose MediaBox, rotation, or user unit is invalid.
    page_geometry: tuple[PageGeometry | None, ...]
    page_annotations: tuple[PageAnnotations, ...]
    reachable_refs: tuple[ObjectRef, ...]
    null_refs: tuple[ObjectRef, ...]
    self_declared_xref_generations: tuple[ObjectRef, ...]
    trailing_bytes: int
    catalog_features: CatalogFeatures
    revision_count: int
    has_xref_stream: bool
    encryption: EncryptionInventory | None
    signed: bool
    signatures: SignatureInventory | None
    # The first object number a new revision may allocate.
    next_object_number: int
    # Hex of the final trailer's /ID pair; an incremental revision keeps the first entry.
    document_id: tuple[str, str] | None
    # Whether a linearization dictionary still describes the whole file; an appended revision
    # makes a linearized input nonoptimized.
    linearized: bool

    @property
    def encrypted(self) -> bool:
        """Report whether the document uses encryption."""
        return self.encryption is not None


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Record the outcome of an independently checked probe revision."""

    input_sha256: str
    output_sha256: str
    changed_objects: tuple[ObjectRef, ...]
    original_prefix: bool
