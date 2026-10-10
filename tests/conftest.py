import logging
import os
from collections.abc import Callable, Generator, Iterator
from pathlib import Path

import pikepdf
import pytest
import structlog

from nvert.utils.console import get_console


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's NVERT_* variables and .env file out of every test."""
    for name in list(os.environ):
        if name.startswith("NVERT_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """Undo global logging setup performed by a test."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    config = structlog.get_config()
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers, root.level = handlers, level
    structlog.configure(**config)


@pytest.fixture(autouse=True)
def reset_console() -> Iterator[None]:
    """Build a fresh console for each test from its own environment."""
    get_console.cache_clear()
    yield
    get_console.cache_clear()


@pytest.fixture
def clean_root_logger() -> Generator[logging.Logger]:
    root = logging.getLogger()
    original_handlers, original_level = root.handlers[:], root.level
    root.handlers = []
    yield root
    for h in root.handlers:
        h.close()
    root.handlers = original_handlers
    root.setLevel(original_level)


type PdfFactory = Callable[..., Path]


@pytest.fixture
def make_pdf(tmp_path: Path) -> PdfFactory:
    """Build a one-page PDF with the given content stream and page resources."""

    def factory(
        content: bytes = b"",
        *,
        name: str = "input.pdf",
        resources: Callable[[pikepdf.Pdf], pikepdf.Dictionary] | None = None,
    ) -> Path:
        pdf = pikepdf.new()
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=pikepdf.Array([0, 0, 612, 792]),
            Contents=pikepdf.Stream(pdf, content),
            Resources=resources(pdf) if resources is not None else pikepdf.Dictionary(),
        )
        pdf.pages.append(pikepdf.Page(page))
        path = tmp_path / name
        pdf.save(path)
        return path

    return factory


def _build_image(  # noqa: PLR0913 - one parameter per image dictionary key
    pdf: pikepdf.Pdf,
    data: bytes,
    *,
    width: int,
    height: int,
    color_space: str | None = "/DeviceGray",
    bpc: int | None = 8,
) -> pikepdf.Stream:
    image = pikepdf.Stream(pdf, data)
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = width
    image.Height = height
    if color_space is not None:
        image.ColorSpace = pikepdf.Name(color_space)
    if bpc is not None:
        image.BitsPerComponent = bpc
    return image


type ImageFactory = Callable[..., pikepdf.Stream]


@pytest.fixture
def make_image() -> ImageFactory:
    """Build an image XObject stream."""
    return _build_image
