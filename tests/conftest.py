import logging
import os
from collections.abc import Callable, Generator, Iterator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import cast

import pikepdf
import pytest
import structlog
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.sign import fields, signers

from nvert.utils.console import get_console


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate application settings while preserving the native library location."""
    for name in list(os.environ):
        if name.startswith("NVERT_") and name != "NVERT_NATIVE_PREFIX":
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


@pytest.fixture
def sign_pdf() -> Callable[..., bytes]:
    """Sign PDF bytes with a test certificate."""

    def sign(source: bytes, *, certify: bool = False, lock: bool = False) -> bytes:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test signer")])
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
        writer = IncrementalPdfFileWriter(BytesIO(source))
        if lock:
            fields.append_signature_field(
                writer,
                fields.SigFieldSpec(
                    "Signature1",
                    field_mdp_spec=fields.FieldMDPSpec(action=fields.FieldMDPAction.ALL),
                ),
            )
        output = signers.sign_pdf(
            writer,
            signers.PdfSignatureMetadata(
                field_name="Signature1",
                certify=certify,
                docmdp_permissions=(
                    fields.MDPPerm.NO_CHANGES if certify else fields.MDPPerm.FILL_FORMS
                ),
            ),
            signer,
        )
        return cast(BytesIO, output).getvalue()

    return sign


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
