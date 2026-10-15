from io import BytesIO
from typing import BinaryIO

from pypdf import PdfReader


def strict_pypdf_reader(source: bytes | BinaryIO) -> PdfReader:
    """Open a strict pypdf reader whose malformed-input failures are parser errors."""
    stream = BytesIO(source) if isinstance(source, bytes) else source
    try:
        return PdfReader(stream, strict=True)
    except AttributeError as error:
        # pypdf dereferences some malformed trailers without checking their type.
        raise ValueError(f"malformed trailer: {error}") from error
