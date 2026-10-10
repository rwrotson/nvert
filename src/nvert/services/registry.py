from pathlib import Path

from nvert.services.base import DocumentProcessor
from nvert.services.errors import UnsupportedFormatError

_registry: dict[str, type[DocumentProcessor]] = {}


def register(ext: str, cls: type[DocumentProcessor]) -> None:
    """Register *cls* as the processor for files with extension *ext* (e.g. ``"pdf"``)."""
    _registry[ext.lower().lstrip(".")] = cls


def get_processor(path: Path) -> DocumentProcessor:
    """Return a processor for the format of *path*."""
    ext = path.suffix.lower().lstrip(".")
    if ext not in _registry:
        supported = ", ".join(f".{e}" for e in sorted(_registry))
        raise UnsupportedFormatError(
            f"unsupported format '.{ext}'; supported: {supported or '(none registered)'}"
        )
    return _registry[ext]()
