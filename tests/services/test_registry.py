from pathlib import Path

import pytest

from nvert.services.errors import UnsupportedFormatError
from nvert.services.pdf import PdfProcessor
from nvert.services.registry import get_processor, register


@pytest.mark.parametrize("name", ["document.pdf", "DOCUMENT.PDF"])
def test_get_processor_matches_extension_case_insensitively(name: str) -> None:
    assert isinstance(get_processor(Path(name)), PdfProcessor)


@pytest.mark.parametrize("name", ["document.docx", "document"])
def test_get_processor_rejects_unsupported_format(name: str) -> None:
    with pytest.raises(UnsupportedFormatError, match=r"unsupported format .*supported: \.pdf"):
        get_processor(Path(name))


def test_register_normalizes_extension() -> None:
    register(".PDF", PdfProcessor)
    assert isinstance(get_processor(Path("a.pdf")), PdfProcessor)


def test_get_processor_reports_empty_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nvert.services.registry._registry", {})
    with pytest.raises(UnsupportedFormatError, match=r"\(none registered\)"):
        get_processor(Path("a.pdf"))
