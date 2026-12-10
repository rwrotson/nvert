import hashlib
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from io import BufferedIOBase, BufferedReader, BytesIO
from pathlib import Path
from typing import BinaryIO, Final, Literal, final

from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.errors import LimitReachedError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    PdfObject,
    StreamObject,
    TextStringObject,
)

from nvert.services.pdf.crypt import authenticate
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import (
    PARSER_ERRORS,
    InspectionError,
    RejectionCode,
    require_parser_failure,
)
from nvert.services.pdf.geometry import page_geometry
from nvert.services.pdf.layout import OBJECT_HEADER, body_end, first_free_object_number
from nvert.services.pdf.readers import (
    latest_trailer,
    strict_pyhanko_reader,
    strict_pypdf_reader,
)
from nvert.services.pdf.types import (
    INVENTORY_SCHEMA_VERSION,
    AnnotationInventory,
    AppearanceUse,
    CatalogFeatures,
    DocumentInventory,
    EncryptionInventory,
    InspectionPolicy,
    ObjectRef,
    PageAnnotations,
    PageContents,
    PageResources,
    ResourceBinding,
    ResourceStream,
    SignatureInventory,
)

# AssertionError is narrowed to pyHanko input checks by `require_parser_failure`.
_INSPECTION_FAILURES: Final[tuple[type[Exception], ...]] = (OSError, *PARSER_ERRORS, AssertionError)
# Producers write versions that ISO 32000 never defined, such as 1.8, 1.9, or 2.9; readers treat
# them as the latest known version of their major number.
_VERSION: Final[re.Pattern[str]] = re.compile(r"[12]\.\d\Z")
_CATALOG_VERSION: Final[re.Pattern[str]] = re.compile(r"/[12]\.\d\Z")
_LATEST_MINOR: Final[Mapping[int, int]] = {1: 7, 2: 0}
_RESOURCE_CATEGORIES: Final[tuple[str, ...]] = (
    "/ColorSpace",
    "/ExtGState",
    "/Font",
    "/Pattern",
    "/Properties",
    "/Shading",
    "/XObject",
)


def _page_refs(reader: PdfReader, limit: int) -> tuple[ObjectRef, ...]:
    count = len(reader.pages)
    if count > limit:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds page limit")
    refs = []
    for page in reader.pages:
        ref = page.indirect_reference
        if ref is None:
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "page has no indirect reference"
            )
        refs.append(ObjectRef(ref.idnum, ref.generation))
    return tuple(refs)


def _is_allocated(reader: PdfReader, ref: ObjectRef) -> bool:
    if ref.generation == 0 and ref.number in reader.xref_objStm:
        return True
    offsets = reader.xref.get(ref.generation, {})
    if ref.number not in offsets:
        return False
    if reader.xref_free_entry.get(ref.generation, {}).get(ref.number, False):
        return False
    # Offset 0 holds the header, so an in-use entry there defines no object (written by Quartz).
    return bool(offsets[ref.number])


def _resolve_allocated(reader: PdfReader, value: IndirectObject, ref: ObjectRef) -> PdfObject:
    if not _is_allocated(reader, ref):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, f"dangling object reference: {ref}")
    resolved = value.get_object()
    if resolved is None:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, f"unresolved object reference: {ref}")
    return resolved


# Catalog and trailer subtrees that never affect rendering. A reference in them to an undefined
# object is the null object (ISO 32000-2, 7.3.10); elsewhere it remains a rejection.
_NON_RENDERING_CATALOG_KEYS: Final[frozenset[str]] = frozenset({"/Outlines", "/StructTreeRoot"})
_NON_RENDERING_TRAILER_KEYS: Final[frozenset[str]] = frozenset({"/Info"})


@final
class _Reachability:
    def __init__(self, reader: PdfReader, limit: int) -> None:
        self.reader = reader
        self.limit = limit
        self.seen: set[ObjectRef] = set()
        self.null_refs: set[ObjectRef] = set()

    def visit(self, value: PdfObject) -> PdfObject:
        """Record one strictly resolved reference without walking its children."""
        if not isinstance(value, IndirectObject):
            return value
        ref = ObjectRef(value.idnum, value.generation)
        self.seen.add(ref)
        if len(self.seen) > self.limit:
            raise InspectionError(
                RejectionCode.RESOURCE_LIMIT, "input exceeds reachable-object limit"
            )
        return _resolve_allocated(self.reader, value, ref)

    def walk(self, roots: list[PdfObject], *, allow_null: bool) -> None:
        pending = list(roots)
        while pending:
            value = pending.pop()
            if isinstance(value, IndirectObject):
                ref = ObjectRef(value.idnum, value.generation)
                if ref in self.seen or ref in self.null_refs:
                    continue
                if allow_null and not _is_allocated(self.reader, ref):
                    self.null_refs.add(ref)
                    continue
                pending.append(self.visit(value))
            elif isinstance(value, DictionaryObject):
                pending.extend(value.values())
            elif isinstance(value, ArrayObject):
                pending.extend(value)


def _reachable_refs(
    reader: PdfReader, limit: int
) -> tuple[tuple[ObjectRef, ...], tuple[ObjectRef, ...]]:
    """Return reachable allocated refs and undefined refs read as null outside rendering paths."""
    reachability = _Reachability(reader, limit)
    trailer = reader.trailer
    deferred = [trailer.raw_get(key) for key in _NON_RENDERING_TRAILER_KEYS if key in trailer]
    rendering = [
        value
        for key, value in trailer.items()
        if key not in _NON_RENDERING_TRAILER_KEYS and key != "/Root"
    ]
    root = trailer.raw_get("/Root")
    catalog = reachability.visit(root)
    if isinstance(catalog, DictionaryObject):
        for key in catalog:
            target = deferred if key in _NON_RENDERING_CATALOG_KEYS else rendering
            target.append(catalog.raw_get(key))
    reachability.walk(rendering, allow_null=False)
    reachability.walk(deferred, allow_null=True)

    def ordered(refs: set[ObjectRef]) -> tuple[ObjectRef, ...]:
        return tuple(sorted(refs, key=lambda ref: (ref.number, ref.generation)))

    return ordered(reachability.seen), ordered(reachability.null_refs)


def _catalog_features(primary: PdfFileReader, independent: PdfReader) -> CatalogFeatures:
    catalog = independent.trailer["/Root"]
    if not isinstance(catalog, DictionaryObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "catalog is not a dictionary")
    entries = {
        "output_intents": "/OutputIntents",
        "optional_content": "/OCProperties",
        "structure_tree": "/StructTreeRoot",
        "acroform": "/AcroForm",
        "metadata": "/Metadata",
    }
    flags = {name: key in catalog for name, key in entries.items()}
    if any(flags[name] != (key in primary.root) for name, key in entries.items()):
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "catalog features differ")
    return CatalogFeatures(**flags)


def _resource_dictionary(
    reader: PdfReader, node: DictionaryObject, kind: str = "page"
) -> tuple[DictionaryObject, ObjectRef | None]:
    resources = node.raw_get("/Resources")
    dictionary_ref = None
    if isinstance(resources, IndirectObject):
        dictionary_ref = ObjectRef(resources.idnum, resources.generation)
        resources = _resolve_allocated(reader, resources, dictionary_ref)
    if not isinstance(resources, DictionaryObject):
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, f"{kind} resources are not a dictionary"
        )
    return resources, dictionary_ref


def _resource_bindings(
    reader: PdfReader, resources: DictionaryObject, limit: int
) -> tuple[ResourceBinding, ...]:
    bindings: list[ResourceBinding] = []
    for category in _RESOURCE_CATEGORIES:
        if category not in resources:
            continue
        entries = resources.raw_get(category)
        if isinstance(entries, IndirectObject):
            entries = _resolve_allocated(
                reader, entries, ObjectRef(entries.idnum, entries.generation)
            )
        if not isinstance(entries, DictionaryObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, f"resource category is not a dictionary: {category}"
            )
        if len(bindings) + len(entries) > limit:
            raise InspectionError(
                RejectionCode.RESOURCE_LIMIT, "input exceeds resource-binding limit"
            )
        for name in sorted(entries):
            value = entries.raw_get(name)
            target = None
            if isinstance(value, IndirectObject):
                target = ObjectRef(value.idnum, value.generation)
                _resolve_allocated(reader, value, target)
            bindings.append(ResourceBinding(category=category, name=str(name), target=target))
    return tuple(bindings)


def _effective_page_resources(reader: PdfReader, page: ObjectRef, limit: int) -> PageResources:
    current = IndirectObject(page.number, page.generation, reader)
    ancestors: set[ObjectRef] = set()
    while True:
        owner = ObjectRef(current.idnum, current.generation)
        if owner in ancestors:
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "cycle in page parent chain")
        ancestors.add(owner)
        node = _resolve_allocated(reader, current, owner)
        if not isinstance(node, DictionaryObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "page tree node is not a dictionary"
            )
        if "/Resources" in node:
            resources, dictionary_ref = _resource_dictionary(reader, node)
            return PageResources(
                page=page,
                owner=owner,
                dictionary=dictionary_ref,
                categories=tuple(sorted(str(key) for key in resources)),
                bindings=_resource_bindings(reader, resources, limit),
            )
        if "/Parent" not in node:
            return PageResources(page=page, owner=None, dictionary=None, categories=(), bindings=())
        parent = node.raw_get("/Parent")
        if not isinstance(parent, IndirectObject):
            raise InspectionError(RejectionCode.MALFORMED_INPUT, "page parent is not indirect")
        current = parent


def _page_resources(
    reader: PdfReader, pages: tuple[ObjectRef, ...], limit: int
) -> tuple[PageResources, ...]:
    result = []
    binding_count = 0
    for page in pages:
        # The remaining budget bounds each call, so the running total never exceeds the limit.
        resources = _effective_page_resources(reader, page, limit - binding_count)
        binding_count += len(resources.bindings)
        result.append(resources)
    return tuple(result)


def _resource_streams(
    reader: PdfReader,
    refs: tuple[ObjectRef, ...],
    limit: int,
    binding_count: int,
) -> tuple[ResourceStream, ...]:
    streams = []
    for ref in refs:
        value = _resolve_allocated(reader, IndirectObject(ref.number, ref.generation, reader), ref)
        if not isinstance(value, StreamObject):
            continue
        kind: Literal["form", "tiling_pattern"]
        if resolved_get(value, "/Subtype") == "/Form":
            kind = "form"
        elif resolved_get(value, "/PatternType") == 1:
            kind = "tiling_pattern"
        else:
            continue
        if "/Resources" in value:
            resources, dictionary_ref = _resource_dictionary(reader, value, "stream")
            categories = tuple(sorted(str(key) for key in resources))
            bindings = _resource_bindings(reader, resources, limit - binding_count)
        else:
            dictionary_ref = None
            categories = ()
            bindings = ()
        binding_count += len(bindings)
        streams.append(
            ResourceStream(
                stream=ref,
                kind=kind,
                resources_present="/Resources" in value,
                dictionary=dictionary_ref,
                categories=categories,
                bindings=bindings,
                struct_parent="/StructParent" in value or "/StructParents" in value,
            )
        )
    return tuple(streams)


def _type3_fonts(value: PdfObject) -> list[DictionaryObject]:
    """Return Type 3 font dictionaries held directly in a value, without following references."""
    fonts = []
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, DictionaryObject):
            if resolved_get(item, "/Subtype") == "/Type3":
                fonts.append(item)
            pending.extend(item.raw_get(key) for key in item)
        elif isinstance(item, ArrayObject):
            pending.extend(item)
    return fonts


def _glyph_streams(reader: PdfReader, refs: tuple[ObjectRef, ...]) -> tuple[ObjectRef, ...]:
    glyphs: set[ObjectRef] = set()
    for ref in refs:
        # A stream dictionary, such as a Form's resources, can hold a direct font too.
        value = _resolve_allocated(reader, IndirectObject(ref.number, ref.generation, reader), ref)
        for font in _type3_fonts(value):
            # dict.get returns an indirect /CharProcs reference unresolved.
            procs = font.raw_get("/CharProcs") if "/CharProcs" in font else None
            if isinstance(procs, IndirectObject):
                procs = _resolve_allocated(reader, procs, ObjectRef(procs.idnum, procs.generation))
            if not isinstance(procs, DictionaryObject):
                continue
            glyphs.update(
                ObjectRef(proc.idnum, proc.generation)
                for proc in (procs.raw_get(name) for name in procs)
                if isinstance(proc, IndirectObject)
            )
    return tuple(sorted(glyphs, key=lambda ref: (ref.number, ref.generation)))


def _content_stream_ref(reader: PdfReader, value: PdfObject) -> ObjectRef:
    if not isinstance(value, IndirectObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "page content is not indirect")
    ref = ObjectRef(value.idnum, value.generation)
    if not isinstance(_resolve_allocated(reader, value, ref), StreamObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "page content is not a stream")
    return ref


def _page_node(reader: PdfReader, page: ObjectRef) -> DictionaryObject:
    node = _resolve_allocated(reader, IndirectObject(page.number, page.generation, reader), page)
    if not isinstance(node, DictionaryObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "page is not a dictionary")
    return node


def _page_contents(reader: PdfReader, pages: tuple[ObjectRef, ...]) -> tuple[PageContents, ...]:
    result = []
    for page in pages:
        node = _page_node(reader, page)
        if "/Contents" not in node:
            result.append(PageContents(page=page, form="absent", array=None, streams=()))
            continue
        value = node.raw_get("/Contents")
        array_ref = None
        if isinstance(value, IndirectObject):
            ref = ObjectRef(value.idnum, value.generation)
            resolved = _resolve_allocated(reader, value, ref)
            if isinstance(resolved, StreamObject):
                result.append(PageContents(page=page, form="stream", array=None, streams=(ref,)))
                continue
            array_ref = ref
            value = resolved
        if not isinstance(value, ArrayObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "page contents are not a stream or array"
            )
        streams = tuple(_content_stream_ref(reader, item) for item in value)
        result.append(PageContents(page=page, form="array", array=array_ref, streams=streams))
    return tuple(result)


def _appearance_stream_ref(reader: PdfReader, value: PdfObject) -> ObjectRef:
    if not isinstance(value, IndirectObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "appearance stream is not indirect")
    ref = ObjectRef(value.idnum, value.generation)
    if not isinstance(_resolve_allocated(reader, value, ref), StreamObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "appearance value is not a stream")
    return ref


def _appearance_uses(reader: PdfReader, appearance: DictionaryObject) -> tuple[AppearanceUse, ...]:
    uses = []
    for kind in ("/N", "/R", "/D"):
        if kind not in appearance:
            continue
        value = appearance.raw_get(kind)
        if isinstance(value, IndirectObject):
            ref = ObjectRef(value.idnum, value.generation)
            resolved = _resolve_allocated(reader, value, ref)
            if isinstance(resolved, StreamObject):
                uses.append(AppearanceUse(kind=kind, state=None, stream=ref))
                continue
            value = resolved
        if isinstance(value, StreamObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "appearance stream is not indirect"
            )
        if not isinstance(value, DictionaryObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "appearance entry is not a stream or state map"
            )
        uses.extend(
            AppearanceUse(
                kind=kind,
                state=str(state),
                stream=_appearance_stream_ref(reader, value.raw_get(state)),
            )
            for state in sorted(value)
            # A state named by a name or null has no stream to draw; the interpreter skips it too.
            if not isinstance(value.raw_get(state), (NameObject, NullObject))
        )
    return tuple(uses)


def _inert_direct_annotation(value: PdfObject) -> bool:
    """Report a direct annotation without an appearance or color entry, which draws nothing.

    Such annotations, typically links without a border color, are left where they are; one that
    could draw is still rejected because it cannot be revised on its own.
    """
    return (
        isinstance(value, DictionaryObject)
        and not isinstance(value, IndirectObject)
        and not any(key in value for key in ("/AP", "/C", "/IC", "/DA", "/MK", "/BS"))
    )


def _annotation_inventory(reader: PdfReader, value: PdfObject) -> AnnotationInventory:
    if not isinstance(value, IndirectObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "annotation is not indirect")
    ref = ObjectRef(value.idnum, value.generation)
    annotation = _resolve_allocated(reader, value, ref)
    if not isinstance(annotation, DictionaryObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "annotation is not a dictionary")
    subtype = annotation.raw_get("/Subtype") if "/Subtype" in annotation else None
    if subtype is not None and not isinstance(subtype, NameObject):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "annotation subtype is not a name")
    selected_state = annotation.raw_get("/AS") if "/AS" in annotation else None
    if selected_state is not None and not isinstance(selected_state, NameObject):
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, "annotation appearance state is not a name"
        )
    appearance_entries: tuple[str, ...] = ()
    appearances: tuple[AppearanceUse, ...] = ()
    if "/AP" in annotation:
        appearance = annotation.raw_get("/AP")
        if isinstance(appearance, IndirectObject):
            appearance = _resolve_allocated(
                reader, appearance, ObjectRef(appearance.idnum, appearance.generation)
            )
        if not isinstance(appearance, DictionaryObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "annotation appearance is not a dictionary"
            )
        appearance_entries = tuple(sorted(str(key) for key in appearance))
        appearances = _appearance_uses(reader, appearance)
    color_entries = tuple(key for key in ("/C", "/DA", "/IC", "/MK") if key in annotation)
    return AnnotationInventory(
        ref=ref,
        subtype=str(subtype) if subtype is not None else None,
        appearance_entries=appearance_entries,
        appearance_state=str(selected_state) if selected_state is not None else None,
        appearances=appearances,
        color_entries=color_entries,
    )


def _page_annotations(
    reader: PdfReader, pages: tuple[ObjectRef, ...], limit: int
) -> tuple[PageAnnotations, ...]:
    result = []
    total = 0
    for page in pages:
        node = _page_node(reader, page)
        if "/Annots" not in node:
            result.append(PageAnnotations(page=page, array=None, annotations=()))
            continue
        annotations = node.raw_get("/Annots")
        array_ref = None
        if isinstance(annotations, IndirectObject):
            array_ref = ObjectRef(annotations.idnum, annotations.generation)
            annotations = _resolve_allocated(reader, annotations, array_ref)
        if not isinstance(annotations, ArrayObject):
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "page annotations are not an array"
            )
        total += len(annotations)
        if total > limit:
            raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds annotation limit")
        result.append(
            PageAnnotations(
                page=page,
                array=array_ref,
                annotations=tuple(
                    _annotation_inventory(reader, item)
                    for item in annotations
                    if not _inert_direct_annotation(item)
                ),
            )
        )
    return tuple(result)


_DOCUMENT_ID_PARTS: Final[int] = 2
# ISO 32000-2, Annex F: the linearization dictionary is the first object, in the first 1024 bytes.
_LINEARIZATION_WINDOW: Final[int] = 1024


def _id_part(value: PdfObject) -> str:
    if isinstance(value, TextStringObject):
        return value.original_bytes.hex()
    if isinstance(value, ByteStringObject):
        return bytes(value).hex()
    raise InspectionError(RejectionCode.MALFORMED_INPUT, "document ID entry is not a string")


def _document_id(reader: PdfReader) -> tuple[str, str] | None:
    """Return the hex /ID pair of the final trailer, which carries no encrypted strings."""
    value = resolved_get(reader.trailer, "/ID")
    if value is None:
        return None
    if not isinstance(value, ArrayObject) or len(value) != _DOCUMENT_ID_PARTS:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "document ID is not a pair")
    return _id_part(value[0].get_object()), _id_part(value[1].get_object())


def _linearized(reader: PdfReader, data: bytes) -> bool:
    """Report whether the first object is a linearization dictionary for the whole file."""
    header = OBJECT_HEADER.search(data, 0, _LINEARIZATION_WINDOW)
    if header is None:
        return False
    ref = ObjectRef(int(header.group(1)), int(header.group(2)))
    if not _is_allocated(reader, ref):
        return False
    first = reader.get_object(IndirectObject(ref.number, ref.generation, reader))
    if not isinstance(first, DictionaryObject) or "/Linearized" not in first:
        return False
    length = resolved_get(first, "/L")
    return isinstance(length, int) and int(length) == len(data)


def _check_size(size: int, policy: InspectionPolicy) -> None:
    if size > policy.max_input_bytes:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "input exceeds byte limit")


def _check_input(source: Path, policy: InspectionPolicy) -> None:
    try:
        size = source.stat().st_size
    except OSError as error:
        raise InspectionError(RejectionCode.INPUT_IO, f"cannot stat input: {error}") from error
    _check_size(size, policy)


@contextmanager
def open_regular_input(source: Path) -> Iterator[BufferedReader]:
    """Open a regular input without blocking if its path changes to a FIFO."""
    try:
        if not stat.S_ISREG(source.stat().st_mode):
            raise InspectionError(RejectionCode.INPUT_IO, "input is not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        descriptor = os.open(source, flags)
    except OSError as error:
        raise InspectionError(RejectionCode.INPUT_IO, f"cannot open input: {error}") from error
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise InspectionError(RejectionCode.INPUT_IO, "input is not a regular file")
        yield stream


_INPUT_READ_BLOCK_SIZE: Final[int] = 1024**2


def read_bounded_input(stream: BufferedIOBase, size: int) -> bytes:
    """Read up to size bytes from an open input in bounded blocks."""
    with BytesIO() as data:
        while size > 0 and (chunk := stream.read1(min(size, _INPUT_READ_BLOCK_SIZE))):
            data.write(chunk)
            size -= len(chunk)
        return data.getvalue()


def read_regular_input(source: Path, size: int) -> bytes:
    """Read up to size bytes from a regular input without read-ahead."""
    with open_regular_input(source) as stream:
        return read_bounded_input(stream, size)


def _header_version(stream: BinaryIO) -> str:
    header = stream.read(len(b"%PDF-1.0"))
    if len(header) != len(b"%PDF-1.0") or not header.startswith(b"%PDF-"):
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "missing PDF header")
    version = header[5:].decode("ascii")
    if _VERSION.fullmatch(version) is None:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid PDF header version")
    return version


def _check_catalog_version(reader: PdfFileReader) -> None:
    version = resolved_get(reader.root, "/Version")
    if version is not None and _CATALOG_VERSION.fullmatch(str(version)) is None:
        raise InspectionError(RejectionCode.MALFORMED_INPUT, "invalid catalog version")


def _entry(dictionary: object, key: str) -> object:
    # pyHanko's dictionaries resolve references on item access only, like pypdf's.
    return dictionary[key] if isinstance(dictionary, dict) and key in dictionary else None


def _docmdp_permission(root: object) -> int | None:
    signature = _entry(_entry(root, "/Perms"), "/DocMDP")
    if signature is None:
        return None
    references = _entry(signature, "/Reference")
    for reference in references if isinstance(references, list) else ():
        permission = _entry(_entry(reference, "/TransformParams"), "/P")
        if isinstance(permission, int):
            # pyHanko's numbers keep a document reference; the inventory holds a plain int.
            return int(permission)
    # A DocMDP signature without /P grants the default permission level 2.
    return 2


def _signature_inventory(reader: PdfFileReader) -> SignatureInventory | None:
    signatures = reader.embedded_signatures
    if not signatures:
        return None
    return SignatureInventory(
        count=len(signatures),
        docmdp_permission=_docmdp_permission(reader.root),
        locked_fields=any("/Lock" in signature.sig_field for signature in signatures),
    )


def _check_encryption_agreement(
    primary: PdfFileReader, independent: PdfReader, encryption: EncryptionInventory | None
) -> None:
    # qpdf reads /Encrypt only from the last trailer; pyHanko and pypdf also inherit it.
    inherited = encryption is not None and "/Encrypt" not in latest_trailer(primary)
    if inherited or independent.is_encrypted != (encryption is not None):
        raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "encryption status differs")


def _inspect_stream(stream: BytesIO, size: int, policy: InspectionPolicy) -> DocumentInventory:
    try:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        header_version = _header_version(stream)
        end = body_end(stream.getvalue(), policy.max_trailing_bytes)
        if end is None:
            raise InspectionError(
                RejectionCode.MALFORMED_INPUT, "missing %%EOF or unsafe bytes after it"
            )
        stream.seek(0)
        primary, self_declared = strict_pyhanko_reader(stream, policy.password)
        encryption = authenticate(primary, policy.password)
        _check_catalog_version(primary)
        major, minor = primary.input_version
        version = f"{major}.{min(minor, _LATEST_MINOR.get(major, minor))}"
        revisions = primary.total_revisions
        has_xref_stream = primary.has_xref_stream or primary.xrefs.hybrid_xrefs_present
        signatures = _signature_inventory(primary)
        stream.seek(0)
        independent = strict_pypdf_reader(stream, policy.password)
        _check_encryption_agreement(primary, independent, encryption)
        page_refs = _page_refs(independent, policy.max_pages)
        page_resources = _page_resources(independent, page_refs, policy.max_reachable_objects)
        page_contents = _page_contents(independent, page_refs)
        page_annotations = _page_annotations(independent, page_refs, policy.max_reachable_objects)
        reachable_refs, null_refs = _reachable_refs(independent, policy.max_reachable_objects)
        resource_streams = _resource_streams(
            independent,
            reachable_refs,
            policy.max_reachable_objects,
            sum(len(resources.bindings) for resources in page_resources),
        )
        catalog_features = _catalog_features(primary, independent)
        referenced = {ref.number for ref in (*reachable_refs, *null_refs)}
        if any(ref.number in referenced for ref in self_declared):
            raise InspectionError(
                RejectionCode.PARSER_DISAGREEMENT, "self-declared xref stream is referenced"
            )
        page_count = len(page_refs)
        if page_count != int(primary.root["/Pages"]["/Count"]):
            raise InspectionError(RejectionCode.PARSER_DISAGREEMENT, "page count differs")
        declared_size = int(primary.trailer["/Size"])
        try:
            next_number = first_free_object_number(
                stream.getvalue(), declared_size, policy.max_trailing_bytes
            )
        except ValueError:
            # The writer rejects such a layout; planning still numbers from the declared size.
            next_number = declared_size
        return DocumentInventory(
            schema_version=INVENTORY_SCHEMA_VERSION,
            input_sha256=digest,
            input_bytes=size,
            header_version=header_version,
            effective_version=version,
            page_count=page_count,
            page_refs=page_refs,
            page_resources=page_resources,
            resource_streams=resource_streams,
            glyph_streams=_glyph_streams(independent, reachable_refs),
            page_contents=page_contents,
            page_geometry=page_geometry(primary, independent, page_refs),
            page_annotations=page_annotations,
            reachable_refs=reachable_refs,
            null_refs=null_refs,
            self_declared_xref_generations=self_declared,
            trailing_bytes=size - end,
            catalog_features=catalog_features,
            revision_count=revisions,
            has_xref_stream=has_xref_stream,
            encryption=encryption,
            signed=signatures is not None,
            signatures=signatures,
            next_object_number=next_number,
            document_id=_document_id(independent),
            linearized=_linearized(independent, stream.getvalue()),
        )
    except InspectionError:
        raise
    except LimitReachedError as error:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, f"parser limit: {error}") from error
    except _INSPECTION_FAILURES as error:
        require_parser_failure(error)
        raise InspectionError(
            RejectionCode.MALFORMED_INPUT, f"cannot inspect PDF: {type(error).__name__}: {error}"
        ) from error


def inspect_bytes(source: bytes, policy: InspectionPolicy | None = None) -> DocumentInventory:
    """Inventory an immutable PDF byte snapshot with two independent parsers."""
    policy = policy or InspectionPolicy()
    _check_size(len(source), policy)
    with BytesIO(source) as stream:
        return _inspect_stream(stream, len(source), policy)


def inspect_document(source: Path, policy: InspectionPolicy | None = None) -> DocumentInventory:
    """Inventory a bounded byte snapshot read from a PDF path."""
    policy = policy or InspectionPolicy()
    return inspect_bytes(read_input_snapshot(source, policy), policy)


def read_input_snapshot(source: Path, policy: InspectionPolicy) -> bytes:
    """Read a bounded byte snapshot from a regular input file."""
    _check_input(source, policy)
    try:
        snapshot = read_regular_input(source, policy.max_input_bytes + 1)
    except OSError as error:
        raise InspectionError(RejectionCode.INPUT_IO, f"cannot read input: {error}") from error
    _check_size(len(snapshot), policy)
    return snapshot
