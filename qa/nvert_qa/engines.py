import hashlib
import importlib.metadata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

import numpy as np


@dataclass(frozen=True, slots=True)
class EngineIdentity:
    """Record every renderer setting that affects image comparison."""

    name: str
    version: str
    library_sha256: str
    dpi: int
    antialiasing: str
    icc: bool
    annotations: bool
    forms: bool
    font_list_sha256: str

    def as_dict(self) -> dict[str, str | int | bool]:
        """Return a JSON-compatible identity."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TextChar:
    """Record an extracted character and its page-space rectangle."""

    value: str
    box: tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class RenderedPage:
    """Hold one transparent RGBA render and independent geometry data."""

    rgba: np.ndarray
    identity: EngineIdentity
    text: tuple[TextChar, ...]
    vector_bboxes: tuple[tuple[str, tuple[float, float, float, float]], ...]
    requested_dpi: int | None = None
    """DPI requested before the worker lowered it to fit the pixel limit."""


class EngineAdapter(Protocol):
    """Render and inspect one PDF page under fixed settings."""

    name: str

    def page_size(self, pdf_bytes: bytes, page: int) -> tuple[float, float]:
        """Return the displayed page width and height in points."""

    def render(self, pdf_bytes: bytes, page: int, dpi: int) -> RenderedPage:
        """Render a zero-based page with transparent background."""


def unpremultiply(rgba: np.ndarray) -> np.ndarray:
    """Convert premultiplied RGBA to the straight alpha that PDFium and the oracle use."""
    alpha = rgba[:, :, 3:4].astype(np.uint32)
    color = rgba[:, :, :3].astype(np.uint32)
    safe = np.maximum(alpha, 1)
    straight = np.where(alpha > 0, np.minimum((color * 255 + safe // 2) // safe, 255), 0)
    return np.concatenate([straight.astype(np.uint8), rgba[:, :, 3:4]], axis=2)


def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _font_hash() -> str:
    roots = (Path("/System/Library/Fonts"), Path("/Library/Fonts"), Path("/usr/share/fonts"))
    entries: list[str] = []
    for root in roots:
        if root.exists():
            entries.extend(
                f"{path}:{path.stat().st_size}:{path.stat().st_mtime_ns}"
                for path in root.rglob("*")
                if path.is_file()
            )
    return hashlib.sha256("\n".join(sorted(entries)).encode()).hexdigest()


def _library_hash(distribution: str, names: tuple[str, ...]) -> str:
    package = importlib.metadata.distribution(distribution)
    for item in package.files or ():
        path = Path(str(package.locate_file(item)))
        if path.name in names and path.is_file():
            return _file_hash(path)
    raise RuntimeError(f"cannot identify the native {distribution} library")


def environment_fingerprint() -> dict[str, str]:
    """Identify installed render binaries and fonts without importing native modules."""
    return {
        "pdfium_package": importlib.metadata.version("pypdfium2"),
        "pdfium_library": _library_hash(
            "pypdfium2", ("pdfium.raw.so", "libpdfium.so", "libpdfium.dylib", "pdfium.dll")
        ),
        "mupdf_package": importlib.metadata.version("pymupdf"),
        "mupdf_library": _library_hash("pymupdf", ("libmupdf.so", "libmupdf.dylib", "_mupdf.pyd")),
        "fonts": _font_hash(),
    }


class PdfiumEngine:
    """Render pages through PDFium with explicit transparent settings."""

    name = "pdfium"

    def page_size(self, pdf_bytes: bytes, page: int) -> tuple[float, float]:
        """Return the PDFium page size."""
        import pypdfium2 as pdfium  # type: ignore[import-untyped]  # noqa: PLC0415 - untyped native worker library

        width, height = pdfium.PdfDocument(pdf_bytes)[page].get_size()
        return float(width), float(height)

    def render(self, pdf_bytes: bytes, page: int, dpi: int) -> RenderedPage:
        """Render and extract page text in PDFium."""
        import pypdfium2 as pdfium  # noqa: PLC0415 - untyped native worker library

        document = pdfium.PdfDocument(pdf_bytes)
        document.init_forms()
        pdf_page = document[page]
        bitmap = pdf_page.render(
            scale=dpi / 72,
            may_draw_forms=True,
            fill_color=(0, 0, 0, 0),
            optimize_mode=None,
            draw_annots=True,
        )
        rgba = np.asarray(bitmap.to_pil().convert("RGBA")).copy()
        text_page = pdf_page.get_textpage()
        chars = tuple(
            TextChar(text_page.get_text_range(index, 1), tuple(text_page.get_charbox(index)))
            for index in range(text_page.count_chars())
        )
        identity = EngineIdentity(
            name=self.name,
            version=str(pdfium.PDFIUM_INFO.version),
            library_sha256=_library_hash(
                "pypdfium2", ("pdfium.raw.so", "libpdfium.dylib", "pdfium.dll")
            ),
            dpi=dpi,
            antialiasing="default-no-lcd",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, chars, ())


class MupdfEngine:
    """Render pages through MuPDF with fixed antialiasing and ICC policy."""

    name = "mupdf"

    def page_size(self, pdf_bytes: bytes, page: int) -> tuple[float, float]:
        """Return the MuPDF page rectangle size."""
        import pymupdf  # noqa: PLC0415 - native module stays in render worker

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:  # type: ignore[no-untyped-call]
            rect = document[page].rect
            return float(rect.width), float(rect.height)

    def render(self, pdf_bytes: bytes, page: int, dpi: int) -> RenderedPage:
        """Render and extract page geometry in MuPDF."""
        import pymupdf  # noqa: PLC0415 - native module stays in render worker

        # These native methods have no callable annotations in the installed bindings.
        pymupdf.TOOLS.set_aa_level(8)  # type: ignore[no-untyped-call]
        pymupdf.TOOLS.set_icc(True)  # type: ignore[no-untyped-call]
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:  # type: ignore[no-untyped-call]
            pdf_page = document[page]
            pixmap = pdf_page.get_pixmap(dpi=dpi, alpha=True, colorspace=pymupdf.csRGB, annots=True)
            rgba = unpremultiply(
                np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                    pixmap.height, pixmap.width, pixmap.n
                )
            )
            raw = pdf_page.get_text("rawdict")
            chars = tuple(
                TextChar(char["c"], tuple(char["bbox"]))
                for block in raw["blocks"]
                if "lines" in block
                for line in block["lines"]
                for span in line["spans"]
                for char in span["chars"]
            )
            boxes = tuple((kind, tuple(box)) for kind, box in pdf_page.get_bboxlog())
        identity = EngineIdentity(
            name=self.name,
            version=pymupdf.VersionBind,
            library_sha256=_library_hash(
                "pymupdf", ("libmupdf.dylib", "libmupdf.so", "_mupdf.pyd")
            ),
            dpi=dpi,
            antialiasing="8-straight-alpha",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, chars, boxes)


_ENGINE_TYPES: dict[str, type[PdfiumEngine | MupdfEngine]] = {
    "pdfium": PdfiumEngine,
    "mupdf": MupdfEngine,
}
ENGINE_NAMES = tuple(_ENGINE_TYPES)
# A rendered page array is height x width x channels.
IMAGE_DIMENSIONS = 3


def engine_named(name: str) -> EngineAdapter:
    """Construct a supported renderer by its report name."""
    engine = _ENGINE_TYPES.get(name)
    if engine is None:
        raise ValueError(f"unknown renderer: {name}")
    return engine()
