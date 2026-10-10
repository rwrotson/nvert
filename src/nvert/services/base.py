from pathlib import Path
from typing import Protocol

from nvert.services.modes import ImageMode


class DocumentProcessor(Protocol):
    """Invert the colors of one document format."""

    def invert(self, source: Path, dest: Path, *, images: ImageMode) -> None:
        """Invert all colors in *source* and write the result to *dest*."""
