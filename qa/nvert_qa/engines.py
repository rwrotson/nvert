import functools
import hashlib
import importlib.metadata
import json
import platform
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pikepdf
from PIL import Image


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
    page_extent_px: tuple[float, float] | None = None
    """Exact page width and height in device pixels; edge pixels beyond it are partly off-page."""


class OpenDocument(Protocol):
    """Render pages of one document that stays open for a batch of requests."""

    page_count: int

    def page_size(self, page: int) -> tuple[float, float]:
        """Return the displayed page width and height in points."""

    def render(self, page: int, dpi: int) -> RenderedPage:
        """Render a zero-based page with transparent background."""

    def close(self) -> None:
        """Release the native document."""


class EngineAdapter(Protocol):
    """Open PDF documents under fixed render settings."""

    name: str

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a document for rendering."""


def unpremultiply(rgba: np.ndarray) -> np.ndarray:
    """Convert premultiplied RGBA to the straight alpha that PDFium and the oracle use."""
    alpha = rgba[:, :, 3:4].astype(np.uint32)
    color = rgba[:, :, :3].astype(np.uint32)
    safe = np.maximum(alpha, 1)
    straight = np.where(alpha > 0, np.minimum((color * 255 + safe // 2) // safe, 255), 0)
    return np.concatenate([straight.astype(np.uint8), rgba[:, :, 3:4]], axis=2)


@functools.cache
def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@functools.cache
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


@functools.cache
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


def selected_environment_fingerprint(engines: tuple[str, ...]) -> dict[str, str]:
    """Identify every selected renderer binary for a resumable QA run."""
    identity = environment_fingerprint()
    if "poppler" in engines:
        executable = shutil.which("pdftocairo")
        if executable is None:
            raise ValueError("Poppler requires pdftocairo on PATH")
        path = Path(executable).resolve(strict=True)
        version = subprocess.run(  # noqa: S603 - resolved renderer and read-only version flag
            [str(path), "-v"], capture_output=True, text=True, check=False, timeout=10
        )
        if version.returncode != 0:
            raise ValueError("cannot identify the installed Poppler renderer")
        identity["poppler_version"] = (version.stderr or version.stdout).splitlines()[0]
        identity["poppler_binary"] = _file_hash(path)
    if "pdfjs" in engines:
        identity.update(_pdfjs_fingerprint())
    if "pdfkit" in engines:
        identity.update(_pdfkit_fingerprint())
    return identity


def _pdfjs_fingerprint() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1] / "pdfjs"
    binaries = list((root / "node_modules").rglob("*.node"))
    node = shutil.which("node")
    if node is None or len(binaries) != 1:
        raise ValueError("PDF.js requires Node.js and npm ci --prefix qa/pdfjs")
    paths = {
        "pdfjs_bundle": root / "node_modules/pdfjs-dist/legacy/build/pdf.mjs",
        "canvas_binary": binaries[0],
        "node_binary": Path(node).resolve(strict=True),
        "npm_lock": root / "package-lock.json",
        "render_script": root / "render.mjs",
    }
    if missing := next((name for name, path in paths.items() if not path.is_file()), None):
        raise ValueError(f"PDF.js dependency is missing: {missing}")
    return {name: _file_hash(path) for name, path in paths.items()}


def _pdfkit_fingerprint() -> dict[str, str]:
    binary = Path(__file__).resolve().parents[1] / "pdfkit/build/pdfkit-render"
    source = binary.parents[1] / "render.swift"
    if platform.system() != "Darwin" or not binary.is_file():
        raise ValueError("PDFKit requires macOS and a built qa/pdfkit renderer")
    return {
        "pdfkit_renderer": _file_hash(binary),
        "pdfkit_source": _file_hash(source),
        "macos_version": platform.mac_ver()[0],
    }


class _PdfiumDocument:
    def __init__(self, pdf_bytes: bytes) -> None:
        import pypdfium2 as pdfium  # type: ignore[import-untyped]  # noqa: PLC0415 - untyped native worker library

        self._document = pdfium.PdfDocument(pdf_bytes)
        self._document.init_forms()
        self.page_count = len(self._document)
        self._version = str(pdfium.PDFIUM_INFO.version)
        self._library = _library_hash(
            "pypdfium2", ("pdfium.raw.so", "libpdfium.dylib", "pdfium.dll")
        )

    def page_size(self, page: int) -> tuple[float, float]:
        width, height = self._document[page].get_size()
        return float(width), float(height)

    def render(self, page: int, dpi: int) -> RenderedPage:
        pdf_page = self._document[page]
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
            name=PdfiumEngine.name,
            version=self._version,
            library_sha256=self._library,
            dpi=dpi,
            antialiasing="default-no-lcd",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, chars, ())

    def close(self) -> None:
        self._document.close()


class PdfiumEngine:
    """Render pages through PDFium with explicit transparent settings."""

    name = "pdfium"

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a document in PDFium with forms initialized."""
        return _PdfiumDocument(pdf_bytes)


class _MupdfDocument:
    def __init__(self, pdf_bytes: bytes) -> None:
        import pymupdf  # noqa: PLC0415 - native module stays in render worker

        # These native methods have no callable annotations in the installed bindings.
        pymupdf.TOOLS.set_aa_level(8)  # type: ignore[no-untyped-call]
        # Device colors follow the screen-sRGB policy; MuPDF's CMS maps DeviceGray through a gray
        # profile whose curve differs from sRGB, which no other engine or the oracle assumes.
        pymupdf.TOOLS.set_icc(False)  # type: ignore[no-untyped-call]
        self._pymupdf = pymupdf
        # The installed MuPDF bindings leave most document and page methods unannotated.
        self._document: Any = pymupdf.open(stream=pdf_bytes, filetype="pdf")  # type: ignore[no-untyped-call]
        self.page_count = self._document.page_count
        self._version = str(pymupdf.VersionBind)
        self._library = _library_hash("pymupdf", ("libmupdf.dylib", "libmupdf.so", "_mupdf.pyd"))

    def page_size(self, page: int) -> tuple[float, float]:
        rect = self._document[page].rect
        return float(rect.width), float(rect.height)

    def render(self, page: int, dpi: int) -> RenderedPage:
        pdf_page = self._document[page]
        pixmap = pdf_page.get_pixmap(
            dpi=dpi, alpha=True, colorspace=self._pymupdf.csRGB, annots=True
        )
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
            name=MupdfEngine.name,
            version=self._version,
            library_sha256=self._library,
            dpi=dpi,
            antialiasing="8-straight-alpha",
            icc=False,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, chars, boxes)

    def close(self) -> None:
        self._document.close()


class MupdfEngine:
    """Render pages through MuPDF with fixed antialiasing and ICC policy."""

    name = "mupdf"

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a document in MuPDF with fixed antialiasing and ICC settings."""
        return _MupdfDocument(pdf_bytes)


class _PopplerDocument:
    def __init__(self, pdf_bytes: bytes) -> None:
        executable = shutil.which("pdftocairo")
        if executable is None:
            raise RuntimeError("pdftocairo is required for Poppler rendering")
        self._executable = Path(executable).resolve(strict=True)
        self._temporary = tempfile.TemporaryDirectory(prefix="nvert-poppler-")
        self._root = Path(self._temporary.name)
        self._source = self._root / "source.pdf"
        self._source.write_bytes(pdf_bytes)
        with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
            self._sizes = tuple(self._page_size(page) for page in pdf.pages)
        self.page_count = len(self._sizes)
        version = subprocess.run(  # noqa: S603 - resolved Poppler executable
            [str(self._executable), "-v"], capture_output=True, text=True, check=False, timeout=10
        )
        if version.returncode != 0:
            raise RuntimeError("cannot identify the installed Poppler renderer")
        self._version = (version.stderr or version.stdout).splitlines()[0]
        self._binary_hash = _file_hash(self._executable)

    @staticmethod
    def _page_size(page: pikepdf.Page) -> tuple[float, float]:
        box = page.cropbox
        width, height = float(box[2]) - float(box[0]), float(box[3]) - float(box[1])
        if int(page.obj.get("/Rotate", 0)) % 180:
            return height, width
        return width, height

    def page_size(self, page: int) -> tuple[float, float]:
        return self._sizes[page]

    def render(self, page: int, dpi: int) -> RenderedPage:
        prefix = self._root / f"page-{page + 1}-{dpi}"
        command = [
            str(self._executable),
            "-png",
            "-transp",
            "-cropbox",
            "-antialias",
            "gray",
            "-singlefile",
            "-f",
            str(page + 1),
            "-l",
            str(page + 1),
            "-r",
            str(dpi),
            str(self._source),
            str(prefix),
        ]
        result = subprocess.run(  # noqa: S603 - resolved Poppler executable and fixed flags
            command, capture_output=True, text=True, check=False, timeout=55
        )
        if result.returncode != 0:
            raise RuntimeError(f"Poppler render failed: {result.stderr[-1000:]}")
        with Image.open(prefix.with_suffix(".png")) as image:
            rgba = np.asarray(image.convert("RGBA")).copy()
        identity = EngineIdentity(
            name=PopplerEngine.name,
            version=self._version,
            library_sha256=self._binary_hash,
            dpi=dpi,
            antialiasing="cairo-gray",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, (), ())

    def close(self) -> None:
        self._temporary.cleanup()


class PopplerEngine:
    """Render local release fixtures through the Poppler Cairo command-line tool."""

    name = "poppler"

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a PDF for Poppler release fixture rendering."""
        return _PopplerDocument(pdf_bytes)


class _PdfjsDocument:
    def __init__(self, pdf_bytes: bytes) -> None:
        executable = shutil.which("node")
        package = Path(__file__).resolve().parents[1] / "pdfjs"
        bundle = package / "node_modules/pdfjs-dist/legacy/build/pdf.mjs"
        if executable is None or not bundle.is_file():
            raise RuntimeError("Node.js and npm ci --prefix qa/pdfjs are required for PDF.js")
        self._node = str(Path(executable).resolve(strict=True))
        self._script = package / "render.mjs"
        self._bundle_hash = _file_hash(bundle)
        self._temporary = tempfile.TemporaryDirectory(prefix="nvert-pdfjs-")
        self._root = Path(self._temporary.name)
        self._source = self._root / "source.pdf"
        self._source.write_bytes(pdf_bytes)
        with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
            self._sizes = tuple(_PopplerDocument._page_size(page) for page in pdf.pages)
        self.page_count = len(self._sizes)

    def page_size(self, page: int) -> tuple[float, float]:
        return self._sizes[page]

    def render(self, page: int, dpi: int) -> RenderedPage:
        stem = self._root / f"page-{page + 1}-{dpi}"
        image_path = stem.with_suffix(".png")
        metadata_path = stem.with_suffix(".json")
        result = subprocess.run(  # noqa: S603 - resolved Node executable and fixed script
            [
                self._node,
                str(self._script),
                str(self._source),
                str(page + 1),
                str(dpi),
                str(image_path),
                str(metadata_path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=55,
        )
        if result.returncode != 0:
            raise RuntimeError(f"PDF.js render failed: {result.stderr[-1000:]}")
        metadata = json.loads(metadata_path.read_text())
        if metadata["pageCount"] != self.page_count:
            raise RuntimeError("PDF.js page count differs from the fixture")
        with Image.open(image_path) as image:
            rgba = np.asarray(image.convert("RGBA")).copy()
        identity = EngineIdentity(
            name=PdfjsEngine.name,
            version=(
                f"PDF.js {metadata['pdfjsVersion']} / Canvas {metadata['canvasVersion']} / "
                f"Node {metadata['nodeVersion']}"
            ),
            library_sha256=self._bundle_hash,
            dpi=dpi,
            antialiasing="napi-canvas-default",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, (), ())

    def close(self) -> None:
        self._temporary.cleanup()


class PdfjsEngine:
    """Render local release fixtures through the locked PDF.js Node package."""

    name = "pdfjs"

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a PDF for PDF.js release fixture rendering."""
        return _PdfjsDocument(pdf_bytes)


class _PdfkitDocument:
    def __init__(self, pdf_bytes: bytes) -> None:
        binary = Path(__file__).resolve().parents[1] / "pdfkit/build/pdfkit-render"
        if platform.system() != "Darwin" or not binary.is_file():
            raise RuntimeError("macOS and a built qa/pdfkit renderer are required")
        self._binary = binary
        self._binary_hash = _file_hash(binary)
        self._temporary = tempfile.TemporaryDirectory(prefix="nvert-pdfkit-")
        self._root = Path(self._temporary.name)
        self._source = self._root / "source.pdf"
        self._source.write_bytes(pdf_bytes)
        with pikepdf.open(BytesIO(pdf_bytes)) as pdf:
            self._sizes = tuple(_PopplerDocument._page_size(page) for page in pdf.pages)
        self.page_count = len(self._sizes)

    def page_size(self, page: int) -> tuple[float, float]:
        return self._sizes[page]

    def render(self, page: int, dpi: int) -> RenderedPage:
        stem = self._root / f"page-{page + 1}-{dpi}"
        image_path = stem.with_suffix(".png")
        metadata_path = stem.with_suffix(".json")
        result = subprocess.run(  # noqa: S603 - fixed renderer binary and arguments
            [
                str(self._binary),
                str(self._source),
                str(page),
                str(dpi),
                str(image_path),
                str(metadata_path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=55,
        )
        if result.returncode != 0:
            raise RuntimeError(f"PDFKit render failed: {result.stderr[-1000:]}")
        metadata = json.loads(metadata_path.read_text())
        if metadata["pageCount"] != self.page_count:
            raise RuntimeError("PDFKit page count differs from the fixture")
        with Image.open(image_path) as image:
            rgba = np.asarray(image.convert("RGBA")).copy()
        identity = EngineIdentity(
            name=PdfkitEngine.name,
            version=f"PDFKit {metadata['pdfkitVersion']} / macOS {metadata['macOSVersion']}",
            library_sha256=self._binary_hash,
            dpi=dpi,
            antialiasing="coregraphics-default",
            icc=True,
            annotations=True,
            forms=True,
            font_list_sha256=_font_hash(),
        )
        return RenderedPage(rgba, identity, (), ())

    def close(self) -> None:
        self._temporary.cleanup()


class PdfkitEngine:
    """Render local macOS fixtures through PDFKit and Core Graphics."""

    name = "pdfkit"

    def open(self, pdf_bytes: bytes) -> OpenDocument:
        """Open a PDF for PDFKit release fixture rendering."""
        return _PdfkitDocument(pdf_bytes)


_ENGINE_TYPES: dict[
    str, type[PdfiumEngine | MupdfEngine | PopplerEngine | PdfjsEngine | PdfkitEngine]
] = {
    "pdfium": PdfiumEngine,
    "mupdf": MupdfEngine,
    "poppler": PopplerEngine,
    "pdfjs": PdfjsEngine,
    "pdfkit": PdfkitEngine,
}
# Corpus runs default to PDFium and MuPDF; other engines require explicit selection.
ENGINE_NAMES = ("pdfium", "mupdf")
OPTIONAL_ENGINE_NAMES = ("poppler", "pdfjs", "pdfkit")
# A rendered page array is height x width x channels.
IMAGE_DIMENSIONS = 3


def engine_named(name: str) -> EngineAdapter:
    """Construct a supported renderer by its report name."""
    engine = _ENGINE_TYPES.get(name)
    if engine is None:
        raise ValueError(f"unknown renderer: {name}")
    return engine()
