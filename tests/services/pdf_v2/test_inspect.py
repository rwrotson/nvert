import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pikepdf
import pytest
from pyhanko.pdf_utils.reader import PdfFileReader
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from nvert.services.pdf_v2 import InspectionPolicy, inspect_bytes, inspect_document
from nvert.services.pdf_v2.inspect import InspectionError, _catalog_features
from nvert.services.pdf_v2.types import CatalogFeatures, ObjectRef


def test_inventory_agrees_on_basic_structure(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"% retained comment\n0 0 m 10 10 l S\n")

    result = inspect_document(source)

    assert result.input_sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result.header_version == "1.3"
    assert result.effective_version == "1.3"
    assert result.page_count == 1
    assert result.page_refs == (ObjectRef(3, 0),)
    assert set(result.page_refs) <= set(result.reachable_refs)
    assert result.catalog_features == CatalogFeatures(
        output_intents=False,
        optional_content=False,
        structure_tree=False,
        acroform=False,
        metadata=False,
    )
    assert result.schema_version == 2
    assert result.revision_count == 1
    assert not result.encrypted
    assert not result.signed


def test_byte_snapshot_inventory_matches_file_inventory(make_pdf: Callable[..., Path]) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")

    assert inspect_bytes(source.read_bytes()) == inspect_document(source)


def test_inventory_records_catalog_preservation_features(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    featured = tmp_path / "featured.pdf"
    with pikepdf.open(source) as pdf:
        pdf.Root.OutputIntents = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.GTS_PDFX)])
        pdf.Root.OCProperties = pikepdf.Dictionary(OCGs=pikepdf.Array([]))
        pdf.Root.StructTreeRoot = pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot)
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([]))
        pdf.Root.Metadata = pikepdf.Stream(pdf, b"<x:xmpmeta/>")
        pdf.save(featured)

    inventory = inspect_document(featured)

    assert inventory.catalog_features == CatalogFeatures(
        output_intents=True,
        optional_content=True,
        structure_tree=True,
        acroform=True,
        metadata=True,
    )
    assert inventory.page_refs[0] in inventory.reachable_refs


def test_inventory_rejects_catalog_feature_parser_disagreement() -> None:
    primary = cast(PdfFileReader, Mock(root={"/Metadata": object()}))
    independent = cast(PdfReader, Mock(trailer={"/Root": DictionaryObject()}))

    with pytest.raises(InspectionError, match="catalog features differ") as error:
        _catalog_features(primary, independent)

    assert error.value.code == "PARSER_DISAGREEMENT"


def test_inventory_rejects_non_dictionary_catalog() -> None:
    primary = cast(PdfFileReader, Mock(root={}))
    independent = cast(PdfReader, Mock(trailer={"/Root": object()}))

    with pytest.raises(InspectionError, match="catalog is not a dictionary") as error:
        _catalog_features(primary, independent)

    assert error.value.code == "MALFORMED_INPUT"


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
