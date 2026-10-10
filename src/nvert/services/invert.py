from dataclasses import dataclass
from pathlib import Path

import nvert.services.pdf  # noqa: F401 - registers the PDF processor
from nvert.services.errors import DocumentError, InputNotFoundError
from nvert.services.modes import ImageMode
from nvert.services.registry import get_processor


@dataclass(frozen=True, slots=True)
class InvertResult:
    """Paths and image mode of a completed inversion."""

    source: Path
    output: Path
    images: ImageMode


def default_output_path(source: Path) -> Path:
    """Return ``<stem>_inverted<suffix>`` next to *source*."""
    return source.with_stem(f"{source.stem}_inverted")


def run_invert(source: Path, output: Path | None, images: ImageMode) -> InvertResult:
    """Invert the colors of *source* and write them to *output* or the default path."""
    if not source.is_file():
        raise InputNotFoundError(f"file not found: {source}")

    processor = get_processor(source)
    dest = output if output is not None else default_output_path(source)
    try:
        processor.invert(source, dest, images=images)
    except OSError as error:
        raise DocumentError(f"cannot process {source}: {error}") from error
    return InvertResult(source=source, output=dest, images=images)
