import hashlib
from collections.abc import Callable
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf_v2 import InspectionPolicy, inspect_bytes, inspect_document
from nvert.services.pdf_v2.inspect import InspectionError
from nvert.services.pdf_v2.types import ObjectRef


def test_inventory_agrees_on_basic_structure(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"% retained comment\n0 0 m 10 10 l S\n")

    result = inspect_document(source)

    assert result.input_sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result.header_version == "1.3"
    assert result.effective_version == "1.3"
    assert result.page_count == 1
    assert result.page_refs == (ObjectRef(3, 0),)
    assert result.revision_count == 1
    assert not result.encrypted
    assert not result.signed


def test_byte_snapshot_inventory_matches_file_inventory(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")

    assert inspect_bytes(source.read_bytes()) == inspect_document(source)


def test_inventory_rejects_byte_limit(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(InspectionError, match="byte limit") as error:
        inspect_document(source, InspectionPolicy(max_input_bytes=1))

    assert error.value.code == "RESOURCE_LIMIT"

    with pytest.raises(InspectionError, match="byte limit") as snapshot_error:
        inspect_bytes(source.read_bytes(), InspectionPolicy(max_input_bytes=1))

    assert snapshot_error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_reachable_object_limit(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(InspectionError, match="reachable-object limit") as error:
        inspect_document(source, InspectionPolicy(max_reachable_objects=1))

    assert error.value.code == "RESOURCE_LIMIT"


def test_inventory_rejects_invalid_policy(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()

    with pytest.raises(ValueError, match="positive"):
        inspect_document(source, InspectionPolicy(max_pages=0))
    with pytest.raises(ValueError, match="positive"):
        inspect_document(source, InspectionPolicy(max_reachable_objects=0))


def test_inventory_rejects_missing_header(tmp_path: Path) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"not a PDF")

    with pytest.raises(InspectionError, match="PDF header") as error:
        inspect_document(source)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_header_version(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf()
    original = source.read_bytes()
    source.write_bytes(b"%PDF-1x3" + original[len(b"%PDF-1.3") :])

    with pytest.raises(InspectionError, match="invalid PDF header version") as error:
        inspect_document(source)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_invalid_catalog_version(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    malformed = tmp_path / "malformed-version.pdf"
    with pikepdf.open(source) as pdf:
        pdf.Root.Version = pikepdf.Name("/2x0")
        pdf.save(malformed)

    with pytest.raises(InspectionError, match="invalid catalog version") as error:
        inspect_document(malformed)

    assert error.value.code == "MALFORMED_INPUT"


def test_inventory_rejects_encrypted_input(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    encrypted = tmp_path / "encrypted.pdf"
    with pikepdf.open(source) as pdf:
        pdf.save(encrypted, encryption=pikepdf.Encryption(owner="owner", user="user"))

    with pytest.raises(InspectionError, match="requires credentials") as error:
        inspect_document(encrypted)

    assert error.value.code == "UNSUPPORTED_ENCRYPTION"
