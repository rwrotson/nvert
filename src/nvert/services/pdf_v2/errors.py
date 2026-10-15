from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from typing import Literal

import pikepdf
from pyhanko.pdf_utils.misc import PdfError as PyHankoError
from pypdf.errors import PyPdfError


class RejectionCode(StrEnum):
    """Stable diagnostic codes for rejected V2 requests."""

    MALFORMED_INPUT = "MALFORMED_INPUT"
    PARSER_DISAGREEMENT = "PARSER_DISAGREEMENT"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    UNSUPPORTED_FILTER = "UNSUPPORTED_FILTER"
    UNSUPPORTED_ENCRYPTION = "UNSUPPORTED_ENCRYPTION"
    UNSUPPORTED_SERIALIZATION = "UNSUPPORTED_SERIALIZATION"
    SIGNED_INPUT = "SIGNED_INPUT"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    INVALID_PLAN = "INVALID_PLAN"
    INPUT_IO = "INPUT_IO"
    OUTPUT_EXISTS = "OUTPUT_EXISTS"
    OUTPUT_COLLISION = "OUTPUT_COLLISION"
    OUTPUT_CHANGED = "OUTPUT_CHANGED"
    OUTPUT_IO = "OUTPUT_IO"
    PRESERVATION_CHECK_FAILED = "PRESERVATION_CHECK_FAILED"


class PdfV2Error(Exception):
    """Report a rejected V2 request with a stable diagnostic code."""

    def __init__(self, code: RejectionCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class InspectionError(PdfV2Error):
    """Identify an input that cannot be safely inventoried or decoded."""


class PatchError(PdfV2Error):
    """Report a rejected decoded-content patch set."""


class WriterError(PdfV2Error):
    """Describe a rejected preservation writer request."""


type VerificationCheck = Literal[
    "content_limit",
    "document",
    "edited_stream",
    "existing_objects",
    "plan",
    "revision_bookkeeping",
    "revision_layout",
    "xref_objects",
]


class VerificationError(PdfV2Error):
    """Report an unauthorized change in a candidate revision."""

    def __init__(
        self,
        message: str,
        *,
        check: VerificationCheck,
        code: RejectionCode = RejectionCode.PRESERVATION_CHECK_FAILED,
    ) -> None:
        super().__init__(code, message)
        self.check = check


class PublicationError(PdfV2Error):
    """Describe a rejected or failed atomic publication."""


# Third-party parsers signal malformed input through these types as well as their own bases.
# AttributeError and AssertionError are excluded so that programming errors stay visible.
PARSER_ERRORS: tuple[type[Exception], ...] = (
    PyPdfError,
    PyHankoError,
    pikepdf.PdfError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    ArithmeticError,
    RecursionError,
)


@contextmanager
def parser_errors_as(
    reject: Callable[[str], PdfV2Error], extra: tuple[type[Exception], ...] = ()
) -> Iterator[None]:
    """Convert third-party parser failures into a V2 rejection."""
    try:
        yield
    except PdfV2Error:
        raise
    except (*PARSER_ERRORS, *extra) as error:
        raise reject(f"cannot parse PDF: {type(error).__name__}: {error}") from error
