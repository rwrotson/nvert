from dataclasses import dataclass, fields
from typing import Literal

INVENTORY_SCHEMA_VERSION = 8
# The diagnostic probe appends a PDF comment line, which cannot change page rendering.
DIAGNOSTIC_COMMENT = b"\n% nvert preservation probe\n"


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
class InspectionPolicy:
    """Bound the input size and processing work accepted by V2 services."""

    max_input_bytes: int = 128 * 1024 * 1024
    max_pages: int = 2_000
    max_reachable_objects: int = 100_000
    max_page_content_bytes: int = 4 * 1024 * 1024
    decode_work_factor: int = 4
    max_page_streams: int = 64
    max_lzw_clear_codes: int = 1_024
    max_output_bytes: int = 128 * 1024 * 1024

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"policy limit must be a positive integer: {field.name}")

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
    page_contents: tuple[PageContents, ...]
    page_annotations: tuple[PageAnnotations, ...]
    reachable_refs: tuple[ObjectRef, ...]
    catalog_features: CatalogFeatures
    revision_count: int
    has_xref_stream: bool
    encrypted: bool
    signed: bool


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Record the outcome of an independently checked probe revision."""

    input_sha256: str
    output_sha256: str
    changed_objects: tuple[ObjectRef, ...]
    original_prefix: bool
