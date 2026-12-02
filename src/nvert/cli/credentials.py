import getpass
import sys
from pathlib import Path
from typing import Final

from typer import BadParameter

from nvert.services.pdf.errors import InspectionError, PdfError, RejectionCode
from nvert.services.pdf.inspect import read_regular_input

_MAX_PASSWORD_BYTES: Final[int] = 4096


def _prompt_password() -> str:
    if not sys.stdin.isatty():
        raise BadParameter("--password-prompt requires an interactive terminal")
    try:
        return getpass.getpass("PDF password: ")
    except (EOFError, OSError) as error:
        raise BadParameter("cannot read password from terminal") from error


def load_pdf_password(source_file: Path | None, *, prompt: bool) -> str:
    """Read a PDF password without exposing it in arguments or diagnostics."""
    if source_file is not None and prompt:
        raise BadParameter("choose --password-file or --password-prompt")
    if prompt:
        return _prompt_password()
    if source_file is None:
        return ""
    try:
        encoded = read_regular_input(source_file, _MAX_PASSWORD_BYTES + 1)
    except (InspectionError, OSError) as error:
        raise PdfError(RejectionCode.INPUT_IO, "cannot read password file") from error
    if len(encoded) > _MAX_PASSWORD_BYTES:
        raise BadParameter("password file exceeds 4096 bytes")
    try:
        password = encoded.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BadParameter("password file must contain UTF-8 text") from error
    return password.removesuffix("\r\n").removesuffix("\n")
