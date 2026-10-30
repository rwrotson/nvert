import re
from io import BytesIO
from typing import BinaryIO

from pyhanko.pdf_utils.generic import DictionaryObject
from pyhanko.pdf_utils.misc import PdfStrictReadError
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PasswordType, PdfReader
from pypdf.generic import IndirectObject, StreamObject

from nvert.services.pdf_v2.entries import resolved_get
from nvert.services.pdf_v2.errors import PARSER_ERRORS
from nvert.services.pdf_v2.types import ObjectRef

_ORPHANED_GENERATION = re.compile(
    r"Object with id (\d+) has an orphaned generation: generation (\d+) "
)
_STARTXREF = re.compile(rb"startxref\s+(\d+)")


def strict_pypdf_reader(source: bytes | BinaryIO, password: str = "") -> PdfReader:
    """Open a strict pypdf reader whose malformed-input failures are parser errors."""
    stream = BytesIO(source) if isinstance(source, bytes) else source
    try:
        reader = PdfReader(stream, strict=True)
    except AttributeError as error:
        # pypdf dereferences some malformed trailers without checking their type.
        raise ValueError(f"malformed trailer: {error}") from error
    # Callers authenticate encryption with pyHanko first and pass the same password here.
    if reader.is_encrypted and reader.decrypt(password) == PasswordType.NOT_DECRYPTED:
        raise ValueError("cannot decrypt with the given password")
    return reader


def latest_trailer(reader: PdfFileReader) -> DictionaryObject:
    """Return the final revision's own trailer, without keys pyHanko inherits from earlier ones."""
    # pyHanko keeps parsed trailers newest first; its public trailer view merges all of them.
    return reader.trailer._trailer_revisions[0]


def _self_declared_xref_generations(data: bytes, password: str) -> tuple[ObjectRef, ...]:
    """Return higher-generation entries only if each is an xref stream naming itself."""
    try:
        reader = strict_pypdf_reader(data, password)
        sections = {int(match[1]) for match in _STARTXREF.finditer(data)}
        refs = []
        for generation, entries in reader.xref.items():
            for number, offset in entries.items() if generation else ():
                value = reader.get_object(IndirectObject(number, generation, reader))
                is_xref = (
                    isinstance(value, StreamObject) and resolved_get(value, "/Type") == "/XRef"
                )
                if offset not in sections or not is_xref:
                    return ()
                refs.append(ObjectRef(number, generation))
    except PARSER_ERRORS:
        return ()
    return tuple(sorted(refs, key=lambda ref: (ref.number, ref.generation)))


def strict_pyhanko_reader(
    stream: BytesIO, password: str = ""
) -> tuple[PdfFileReader, tuple[ObjectRef, ...]]:
    """Open a strict pyHanko reader, tolerating only xref streams that declare generation > 0."""
    # PDFTron writes its xref stream as `N 1 obj` and lists it under generation 1 without a prior
    # free entry. pyHanko rejects that orphaned generation in a consistency check that runs after
    # every xref section was parsed strictly; only then is the reader reopened without the check,
    # and restoring `strict` keeps every later object read strict.
    try:
        return PdfFileReader(stream, strict=True), ()
    except PdfStrictReadError as error:
        match = _ORPHANED_GENERATION.match(str(error))
        declared = _self_declared_xref_generations(stream.getvalue(), password) if match else ()
        if match is None or ObjectRef(int(match[1]), int(match[2])) not in declared:
            raise
    stream.seek(0)
    reader = PdfFileReader(stream, strict=False)
    reader.strict = True
    return reader, declared
