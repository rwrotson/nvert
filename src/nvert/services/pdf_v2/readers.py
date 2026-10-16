from io import BytesIO
from typing import BinaryIO

from pypdf import PasswordType, PdfReader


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
