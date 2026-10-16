import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.sign import signers

from nvert.services.pdf_v2 import inspect_document
from nvert.services.pdf_v2.errors import (
    InspectionError,
    PublicationError,
    RejectionCode,
    WriterError,
)
from nvert.services.pdf_v2.publish import publish_comment_probe, publish_content_revision
from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.writer import append_comment_revision


def _signed_pdf(source: bytes) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "V2 test signer")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pkcs12_data = pkcs12.serialize_key_and_certificates(
        b"test", key, certificate, None, serialization.NoEncryption()
    )
    signer = signers.SimpleSigner.load_pkcs12_data(pkcs12_data, other_certs=[])
    output = signers.sign_pdf(
        IncrementalPdfFileWriter(BytesIO(source)),
        signers.PdfSignatureMetadata(field_name="Signature1"),
        signer,
    )
    return cast(BytesIO, output).getvalue()


def test_signed_input_is_inspect_only(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    source.write_bytes(_signed_pdf(source.read_bytes()))
    destination = tmp_path / "signed-output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    with pikepdf.open(source) as pdf:
        ref = ObjectRef(*pdf.pages[0].Contents.objgen)

    assert inspect_document(source).signed
    with pytest.raises(WriterError, match="signed input is inspect-only"):
        append_comment_revision(source.read_bytes(), ref, digest)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, digest, ref)
    assert error.value.code == "SIGNED_INPUT"
    with pytest.raises(PublicationError) as error:
        publish_content_revision(source, destination, digest, None)
    assert error.value.code == "SIGNED_INPUT"
    assert not destination.exists()


def test_password_protected_input_is_rejected_without_output(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    encrypted = tmp_path / "encrypted.pdf"
    destination = tmp_path / "encrypted-output.pdf"
    with pikepdf.open(source) as pdf:
        ref = ObjectRef(*pdf.pages[0].Contents.objgen)
        pdf.save(encrypted, encryption=pikepdf.Encryption(owner="owner", user="user"))
    digest = hashlib.sha256(encrypted.read_bytes()).hexdigest()

    with pytest.raises(InspectionError) as error:
        inspect_document(encrypted)
    assert error.value.code == "UNSUPPORTED_ENCRYPTION"
    with pytest.raises(WriterError, match="encrypted input requires credentials"):
        append_comment_revision(encrypted.read_bytes(), ref, digest)
    with pytest.raises(InspectionError) as error:
        publish_comment_probe(encrypted, destination, digest, ref)
    assert error.value.code == "UNSUPPORTED_ENCRYPTION"
    with pytest.raises(InspectionError) as error:
        publish_content_revision(encrypted, destination, digest, None)
    assert error.value.code == "UNSUPPORTED_ENCRYPTION"
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_malformed_startxref_is_rejected_without_output(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    original = source.read_bytes()
    marker = b"startxref\n"
    position = original.rfind(marker) + len(marker)
    assert position >= len(marker)
    end = original.index(b"\n", position)
    source.write_bytes(original[:position] + b"0" * (end - position) + original[end:])
    destination = tmp_path / "malformed-output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    with pytest.raises(InspectionError) as error:
        inspect_document(source)
    assert error.value.code == "MALFORMED_INPUT"
    with pytest.raises(WriterError) as caught:
        append_comment_revision(source.read_bytes(), ObjectRef(3, 0), digest)
    assert caught.value.code == RejectionCode.MALFORMED_INPUT
    with pytest.raises(InspectionError) as error:
        publish_comment_probe(source, destination, digest, ObjectRef(3, 0))
    assert error.value.code == "MALFORMED_INPUT"
    with pytest.raises(InspectionError) as error:
        publish_content_revision(source, destination, digest, None)
    assert error.value.code == "MALFORMED_INPUT"
    assert not destination.exists()


@pytest.mark.parametrize("revision", ["first", "last"])
@pytest.mark.parametrize("organization", ["classic", "xref_stream"])
def test_malformed_size_in_revision_is_rejected_without_output(
    make_pdf: Callable[..., Path], tmp_path: Path, revision: str, organization: str
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    if organization == "xref_stream":
        organized = tmp_path / "object-streams.pdf"
        with pikepdf.open(source) as pdf:
            pdf.save(
                organized,
                min_version="1.5",
                object_stream_mode=pikepdf.ObjectStreamMode.generate,
            )
        source = organized
    with pikepdf.open(source) as pdf:
        ref = ObjectRef(*pdf.pages[0].Contents.objgen)
    original = source.read_bytes()
    updated = append_comment_revision(original, ref, hashlib.sha256(original).hexdigest())
    declarations = list(re.finditer(rb"/Size (\d+)", updated))
    assert len(declarations) == 2
    target = declarations[0] if revision == "first" else declarations[-1]
    start, end = target.span(1)
    source.write_bytes(updated[:start] + b"0" * (end - start) + updated[end:])
    destination = tmp_path / "malformed-size-output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    with pytest.raises(InspectionError) as error:
        inspect_document(source)
    assert error.value.code == "MALFORMED_INPUT"
    with pytest.raises(WriterError) as caught:
        append_comment_revision(source.read_bytes(), ref, digest)
    assert caught.value.code == RejectionCode.MALFORMED_INPUT
    with pytest.raises(InspectionError) as error:
        publish_content_revision(source, destination, digest, None)
    assert error.value.code == "MALFORMED_INPUT"
    assert not destination.exists()


@pytest.mark.parametrize("entry", ["Contents", "Resources"])
def test_dangling_page_reference_is_rejected_without_output(
    make_pdf: Callable[..., Path], tmp_path: Path, entry: str
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    if entry == "Resources":
        organized = tmp_path / "indirect-resources.pdf"
        with pikepdf.open(source) as pdf:
            pdf.pages[0].Resources = pdf.make_indirect(pikepdf.Dictionary())
            pdf.save(organized)
        source = organized
    original = source.read_bytes()
    target = re.search(rb"/" + entry.encode() + rb" (\d+) (\d+) R", original)
    assert target is not None
    start, end = target.span(1)
    source.write_bytes(original[:start] + b"9" * (end - start) + original[end:])
    destination = tmp_path / "dangling-output.pdf"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    with pytest.raises(InspectionError, match="dangling object reference") as error:
        inspect_document(source)
    assert error.value.code == "MALFORMED_INPUT"
    with pytest.raises(InspectionError) as error:
        publish_comment_probe(source, destination, digest, None)
    assert error.value.code == "MALFORMED_INPUT"
    assert not destination.exists()
