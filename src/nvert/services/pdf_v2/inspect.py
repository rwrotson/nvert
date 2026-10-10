import hashlib
from pathlib import Path

from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError

from nvert.services.pdf_v2.types import DocumentInventory, InspectionPolicy, ObjectRef


class InspectionError(Exception):
    """Identify an input that cannot be safely inventoried."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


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


def _check_input(source: Path, policy: InspectionPolicy) -> int:
    if policy.max_input_bytes <= 0 or policy.max_pages <= 0:
        raise ValueError("inspection limits must be positive")
    try:
        size = source.stat().st_size
    except OSError as error:
        raise InspectionError("INPUT_IO", f"cannot stat input: {error}") from error
    if size > policy.max_input_bytes:
        raise InspectionError("RESOURCE_LIMIT", "input exceeds byte limit")
    return size


def inspect_document(source: Path, policy: InspectionPolicy | None = None) -> DocumentInventory:
    """Read a PDF with two parsers and reject inconsistent structural results."""
    policy = policy or InspectionPolicy()
    size = _check_input(source, policy)
    try:
        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            header_length = len(b"%PDF-1.0")
            header = stream.read(header_length)
            if len(header) != header_length or not header.startswith(b"%PDF-"):
                raise InspectionError("MALFORMED_INPUT", "missing PDF header")
            header_version = header[5:header_length].decode("ascii")
            stream.seek(0)
            primary = PdfFileReader(stream, strict=True)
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
            page_count = len(page_refs)
            if page_count != int(primary.root["/Pages"]["/Count"]):
                raise InspectionError("PARSER_DISAGREEMENT", "page count differs")
            return DocumentInventory(
                schema_version=1,
                input_sha256=digest,
                input_bytes=size,
                header_version=header_version,
                effective_version=version,
                page_count=page_count,
                page_refs=page_refs,
                revision_count=revisions,
                has_xref_stream=has_xref_stream,
                encrypted=encrypted,
                signed=signed,
            )
    except InspectionError:
        raise
    except (OSError, ValueError, KeyError, TypeError, PyHankoReadError, PyPdfReadError) as error:
        raise InspectionError("MALFORMED_INPUT", f"cannot inspect PDF: {error}") from error
