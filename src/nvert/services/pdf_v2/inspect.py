import hashlib
import re
from io import BufferedReader, BytesIO
from pathlib import Path
from typing import BinaryIO

from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, PdfObject, StreamObject

from nvert.services.pdf_v2.types import (
    CatalogFeatures,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    PageContents,
    PageResources,
)


class InspectionError(Exception):
    """Identify an input that cannot be safely inventoried."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_VERSION = re.compile(r"(?:1\.[0-7]|2\.0)\Z")
_CATALOG_VERSION = re.compile(r"/(?:1\.[0-7]|2\.0)\Z")


def _page_refs(reader: PdfReader, limit: int) -> tuple[ObjectRef, ...]:
    count = len(reader.pages)
    if count > limit:
        raise InspectionError("RESOURCE_LIMIT", "input exceeds page limit")
    refs = []
    for page in reader.pages:
        ref = page.indirect_reference
        if ref is None:
            raise InspectionError("PARSER_DISAGREEMENT", "page has no indirect reference")
        refs.append(ObjectRef(ref.idnum, ref.generation))
    return tuple(refs)


def _resolve_allocated(reader: PdfReader, value: IndirectObject, ref: ObjectRef) -> PdfObject:
    allocated = (ref.generation == 0 and ref.number in reader.xref_objStm) or (
        ref.number in reader.xref.get(ref.generation, {})
        and not reader.xref_free_entry.get(ref.generation, {}).get(ref.number, False)
    )
    if not allocated:
        raise InspectionError("MALFORMED_INPUT", f"dangling object reference: {ref}")
    resolved = value.get_object()
    if resolved is None:
        raise InspectionError("MALFORMED_INPUT", f"unresolved object reference: {ref}")
    return resolved


def _reachable_refs(reader: PdfReader, limit: int) -> tuple[ObjectRef, ...]:
    pending: list[PdfObject] = [reader.trailer]
    seen: set[ObjectRef] = set()
    while pending:
        value = pending.pop()
        if isinstance(value, IndirectObject):
            ref = ObjectRef(value.idnum, value.generation)
            if ref in seen:
                continue
            seen.add(ref)
            if len(seen) > limit:
                raise InspectionError("RESOURCE_LIMIT", "input exceeds reachable-object limit")
            pending.append(_resolve_allocated(reader, value, ref))
        elif isinstance(value, DictionaryObject):
            pending.extend(value.values())
        elif isinstance(value, ArrayObject):
            pending.extend(value)
    return tuple(sorted(seen, key=lambda ref: (ref.number, ref.generation)))


def _catalog_features(primary: PdfFileReader, independent: PdfReader) -> CatalogFeatures:
    catalog = independent.trailer["/Root"]
    if not isinstance(catalog, DictionaryObject):
        raise InspectionError("MALFORMED_INPUT", "catalog is not a dictionary")
    entries = {
        "output_intents": "/OutputIntents",
        "optional_content": "/OCProperties",
        "structure_tree": "/StructTreeRoot",
        "acroform": "/AcroForm",
        "metadata": "/Metadata",
    }
    flags = {name: key in catalog for name, key in entries.items()}
    if any(flags[name] != (key in primary.root) for name, key in entries.items()):
        raise InspectionError("PARSER_DISAGREEMENT", "catalog features differ")
    return CatalogFeatures(**flags)


def _resource_dictionary(
    reader: PdfReader, node: DictionaryObject
) -> tuple[DictionaryObject, ObjectRef | None]:
    resources = node.raw_get("/Resources")
    dictionary_ref = None
    if isinstance(resources, IndirectObject):
        dictionary_ref = ObjectRef(resources.idnum, resources.generation)
        resources = _resolve_allocated(reader, resources, dictionary_ref)
    if not isinstance(resources, DictionaryObject):
        raise InspectionError("MALFORMED_INPUT", "page resources are not a dictionary")
    return resources, dictionary_ref


def _effective_page_resources(reader: PdfReader, page: ObjectRef) -> PageResources:
    current = IndirectObject(page.number, page.generation, reader)
    ancestors: set[ObjectRef] = set()
    while True:
        owner = ObjectRef(current.idnum, current.generation)
        if owner in ancestors:
            raise InspectionError("MALFORMED_INPUT", "cycle in page parent chain")
        ancestors.add(owner)
        node = _resolve_allocated(reader, current, owner)
        if not isinstance(node, DictionaryObject):
            raise InspectionError("MALFORMED_INPUT", "page tree node is not a dictionary")
        if "/Resources" in node:
            resources, dictionary_ref = _resource_dictionary(reader, node)
            return PageResources(
                page=page,
                owner=owner,
                dictionary=dictionary_ref,
                categories=tuple(sorted(str(key) for key in resources)),
            )
        if "/Parent" not in node:
            return PageResources(page=page, owner=None, dictionary=None, categories=())
        parent = node.raw_get("/Parent")
        if not isinstance(parent, IndirectObject):
            raise InspectionError("MALFORMED_INPUT", "page parent is not indirect")
        current = parent


def _page_resources(reader: PdfReader, pages: tuple[ObjectRef, ...]) -> tuple[PageResources, ...]:
    return tuple(_effective_page_resources(reader, page) for page in pages)


def _content_stream_ref(reader: PdfReader, value: PdfObject) -> ObjectRef:
    if not isinstance(value, IndirectObject):
        raise InspectionError("MALFORMED_INPUT", "page content is not indirect")
    ref = ObjectRef(value.idnum, value.generation)
    if not isinstance(_resolve_allocated(reader, value, ref), StreamObject):
        raise InspectionError("MALFORMED_INPUT", "page content is not a stream")
    return ref


def _page_contents(reader: PdfReader, pages: tuple[ObjectRef, ...]) -> tuple[PageContents, ...]:
    result = []
    for page in pages:
        node = _resolve_allocated(
            reader, IndirectObject(page.number, page.generation, reader), page
        )
        if not isinstance(node, DictionaryObject):
            raise InspectionError("MALFORMED_INPUT", "page is not a dictionary")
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
            raise InspectionError("MALFORMED_INPUT", "page contents are not a stream or array")
        streams = tuple(_content_stream_ref(reader, item) for item in value)
        result.append(PageContents(page=page, form="array", array=array_ref, streams=streams))
    return tuple(result)


def _check_size(size: int, policy: InspectionPolicy) -> None:
    if policy.max_input_bytes <= 0 or policy.max_pages <= 0 or policy.max_reachable_objects <= 0:
        raise ValueError("inspection limits must be positive")
    if size > policy.max_input_bytes:
        raise InspectionError("RESOURCE_LIMIT", "input exceeds byte limit")


def _check_input(source: Path, policy: InspectionPolicy) -> int:
    try:
        size = source.stat().st_size
    except OSError as error:
        raise InspectionError("INPUT_IO", f"cannot stat input: {error}") from error
    _check_size(size, policy)
    return size


def _header_version(stream: BinaryIO) -> str:
    header = stream.read(len(b"%PDF-1.0"))
    if len(header) != len(b"%PDF-1.0") or not header.startswith(b"%PDF-"):
        raise InspectionError("MALFORMED_INPUT", "missing PDF header")
    version = header[5:].decode("ascii")
    if _VERSION.fullmatch(version) is None:
        raise InspectionError("MALFORMED_INPUT", "invalid PDF header version")
    return version


def _check_catalog_version(reader: PdfFileReader) -> None:
    version = reader.root.get("/Version")
    if version is not None and _CATALOG_VERSION.fullmatch(str(version)) is None:
        raise InspectionError("MALFORMED_INPUT", "invalid catalog version")


def _inspect_stream(
    stream: BytesIO | BufferedReader, size: int, policy: InspectionPolicy
) -> DocumentInventory:
    try:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        header_version = _header_version(stream)
        stream.seek(0)
        primary = PdfFileReader(stream, strict=True)
        _check_catalog_version(primary)
        version = ".".join(map(str, primary.input_version))
        revisions = primary.total_revisions
        has_xref_stream = primary.has_xref_stream or primary.xrefs.hybrid_xrefs_present
        signed = bool(primary.embedded_signatures)
        encrypted = bool(primary.encrypt_dict)
        stream.seek(0)
        independent = PdfReader(stream, strict=True)
        if independent.is_encrypted != encrypted:
            raise InspectionError("PARSER_DISAGREEMENT", "encryption status differs")
        if encrypted:
            raise InspectionError(
                "UNSUPPORTED_ENCRYPTION", "encrypted inventory requires credentials"
            )
        page_refs = _page_refs(independent, policy.max_pages)
        page_resources = _page_resources(independent, page_refs)
        page_contents = _page_contents(independent, page_refs)
        reachable_refs = _reachable_refs(independent, policy.max_reachable_objects)
        catalog_features = _catalog_features(primary, independent)
        page_count = len(page_refs)
        if page_count != int(primary.root["/Pages"]["/Count"]):
            raise InspectionError("PARSER_DISAGREEMENT", "page count differs")
        return DocumentInventory(
            schema_version=4,
            input_sha256=digest,
            input_bytes=size,
            header_version=header_version,
            effective_version=version,
            page_count=page_count,
            page_refs=page_refs,
            page_resources=page_resources,
            page_contents=page_contents,
            reachable_refs=reachable_refs,
            catalog_features=catalog_features,
            revision_count=revisions,
            has_xref_stream=has_xref_stream,
            encrypted=encrypted,
            signed=signed,
        )
    except InspectionError:
        raise
    except (OSError, ValueError, KeyError, TypeError, PyHankoReadError, PyPdfReadError) as error:
        raise InspectionError("MALFORMED_INPUT", f"cannot inspect PDF: {error}") from error


def inspect_bytes(source: bytes, policy: InspectionPolicy | None = None) -> DocumentInventory:
    """Inventory an immutable PDF byte snapshot with two independent parsers."""
    policy = policy or InspectionPolicy()
    _check_size(len(source), policy)
    with BytesIO(source) as stream:
        return _inspect_stream(stream, len(source), policy)


def inspect_document(source: Path, policy: InspectionPolicy | None = None) -> DocumentInventory:
    """Read a PDF with two parsers and reject inconsistent structural results."""
    policy = policy or InspectionPolicy()
    size = _check_input(source, policy)
    try:
        with source.open("rb") as stream:
            return _inspect_stream(stream, size, policy)
    except OSError as error:
        raise InspectionError("MALFORMED_INPUT", f"cannot inspect PDF: {error}") from error
