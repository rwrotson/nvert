from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

import pikepdf
from pyhanko.pdf_utils.misc import PdfError as PyHankoError
from pypdf.errors import PyPdfError

TRANSFER_FUNCTION_MESSAGE: Final[str] = "selected content uses an unsupported transfer function"


class RejectionCode(StrEnum):
    """Stable diagnostic codes for rejected requests."""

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
    INVALID_CONTENT = "INVALID_CONTENT"
    MISSING_RESOURCE = "MISSING_RESOURCE"
    MISSING_SOURCE_PROFILE = "MISSING_SOURCE_PROFILE"
    UNSUPPORTED_COLOR_SPACE = "UNSUPPORTED_COLOR_SPACE"
    UNSUPPORTED_PATTERN = "UNSUPPORTED_PATTERN"
    UNSUPPORTED_SHADING = "UNSUPPORTED_SHADING"
    UNSUPPORTED_INLINE_IMAGE = "UNSUPPORTED_INLINE_IMAGE"
    UNSUPPORTED_IMAGE_TRANSFORM = "UNSUPPORTED_IMAGE_TRANSFORM"
    UNSUPPORTED_FORM_CONTEXT = "UNSUPPORTED_FORM_CONTEXT"
    UNSUPPORTED_TYPE3_FONT = "UNSUPPORTED_TYPE3_FONT"
    UNSUPPORTED_OPERATOR = "UNSUPPORTED_OPERATOR"
    UNSUPPORTED_COLOR_CHANGE = "UNSUPPORTED_COLOR_CHANGE"
    UNSUPPORTED_BLEND_MODE = "UNSUPPORTED_BLEND_MODE"
    UNSUPPORTED_ANNOTATION_APPEARANCE = "UNSUPPORTED_ANNOTATION_APPEARANCE"
    UNSUPPORTED_ANNOTATION_COLOR = "UNSUPPORTED_ANNOTATION_COLOR"
    UNSAFE_RESOURCE_ISOLATION = "UNSAFE_RESOURCE_ISOLATION"
    UNSAFE_TAGGED_CLONE = "UNSAFE_TAGGED_CLONE"
    AMBIGUOUS_BACKGROUND = "AMBIGUOUS_BACKGROUND"
    NATIVE_WORKER_FAILED = "NATIVE_WORKER_FAILED"


class PdfError(Exception):
    """Report a rejected request with a stable diagnostic code."""

    def __init__(self, code: RejectionCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class InspectionError(PdfError):
    """Identify an input that cannot be safely inventoried or decoded."""


class PatchError(PdfError):
    """Report a rejected decoded-content patch set."""


class WriterError(PdfError):
    """Describe a rejected preservation writer request."""


type VerificationCheck = Literal[
    "canvas",
    "content_limit",
    "document",
    "edited_stream",
    "existing_objects",
    "isolation",
    "paint_contract",
    "plan",
    "revision_bookkeeping",
    "revision_layout",
    "xref_objects",
]


class VerificationError(PdfError):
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


class PublicationError(PdfError):
    """Describe a rejected or failed atomic publication."""

    def __init__(
        self,
        code: RejectionCode,
        message: str,
        *,
        published_path: Path | None = None,
        published_paths: tuple[Path, ...] = (),
        retained_backup_paths: tuple[Path, ...] = (),
    ) -> None:
        super().__init__(code, message)
        self.published_path = published_path
        self.published_paths = published_paths
        self.retained_backup_paths = retained_backup_paths


# Third-party parsers signal malformed input through these types as well as their own bases.
# AttributeError and AssertionError are excluded so that programming errors stay visible; see
# `is_parser_assertion` for the one qualified AssertionError source.
PARSER_ERRORS: Final[tuple[type[Exception], ...]] = (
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


def is_parser_assertion(error: BaseException) -> bool:
    """Return whether an AssertionError was raised by a pyHanko input check."""
    # pyHanko checks some input invariants with `assert`, for example ascending xref-stream
    # `/Index` ranges and object-stream types; only an assertion in its own frame qualifies.
    if not isinstance(error, AssertionError):
        return False
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    module = "" if frame is None else str(frame.tb_frame.f_globals.get("__name__", ""))
    return module.startswith("pyhanko.")


def require_parser_failure(error: Exception) -> None:
    """Re-raise an AssertionError that is not a pyHanko input check."""
    if isinstance(error, AssertionError) and not is_parser_assertion(error):
        raise error


@contextmanager
def parser_errors_as(
    reject: Callable[[str], PdfError], extra: tuple[type[Exception], ...] = ()
) -> Iterator[None]:
    """Convert third-party parser failures into a rejection."""
    failures: tuple[type[Exception], ...] = (*PARSER_ERRORS, *extra, AssertionError)
    try:
        yield
    except PdfError:
        raise
    except failures as error:
        require_parser_failure(error)
        raise reject(f"cannot parse PDF: {type(error).__name__}: {error}") from error
