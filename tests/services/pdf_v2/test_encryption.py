import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pikepdf
import pytest

from nvert.services.pdf_v2 import inspect_document
from nvert.services.pdf_v2.errors import InspectionError, RejectionCode, WriterError
from nvert.services.pdf_v2.publish import PublicationOptions, publish_comment_probe
from nvert.services.pdf_v2.readers import strict_pypdf_reader
from nvert.services.pdf_v2.types import (
    DIAGNOSTIC_COMMENT,
    EncryptionInventory,
    InspectionPolicy,
    ObjectRef,
)
from nvert.services.pdf_v2.writer import append_comment_revision

_CONTENT = b"1 0 0 rg 0 0 20 20 re f\n"
# Restrictive permissions, as in distributed books; they do not change how nvert edits.
_LOCKED = pikepdf.Permissions(extract=False, modify_other=False, print_highres=False)


def _encrypted(tmp_path: Path, encryption: pikepdf.Encryption) -> tuple[Path, ObjectRef]:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    page.obj.Contents = pdf.make_stream(_CONTENT)
    source = tmp_path / "encrypted.pdf"
    pdf.save(source, encryption=encryption)
    with pikepdf.open(source, password=encryption.owner) as opened:
        return source, ObjectRef(*opened.pages[0].Contents.objgen)


@pytest.mark.parametrize(
    ("revision", "expected"),
    [(4, EncryptionInventory("AESV2", 4)), (6, EncryptionInventory("AESV3", 6))],
)
def test_empty_user_password_is_edited_like_unencrypted_input(
    tmp_path: Path, revision: Literal[4, 6], expected: EncryptionInventory
) -> None:
    source, ref = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="", R=revision, aes=True, allow=_LOCKED)
    )
    original = source.read_bytes()
    destination = tmp_path / "output.pdf"

    inventory = inspect_document(source)
    publish_comment_probe(source, destination, hashlib.sha256(original).hexdigest(), ref)

    assert inventory.encryption == expected
    assert inventory.encrypted
    output = destination.read_bytes()
    assert output.startswith(original)
    # The appended stream is encrypted with the document key, never written in plain text.
    assert DIAGNOSTIC_COMMENT.strip() not in output[len(original) :]
    with pikepdf.open(source) as before, pikepdf.open(destination) as after:
        assert after.is_encrypted
        assert revision == after.encryption.R
        assert after.trailer.Encrypt.objgen == before.trailer.Encrypt.objgen
        content = after.pages[0].Contents.read_bytes()
        assert content.startswith(_CONTENT)
        assert content.endswith(DIAGNOSTIC_COMMENT)


def test_encryption_inherited_from_an_earlier_trailer_is_rejected(
    tmp_path: Path, dropped_trailer_entry_pdf: Callable[[bytes, bytes], bytes]
) -> None:
    source, ref = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=4, aes=True))
    # qpdf reads the last trailer and sees no /Encrypt; pyHanko and pypdf inherit it.
    data = dropped_trailer_entry_pdf(source.read_bytes(), b"")
    source.write_bytes(data)

    with pytest.raises(InspectionError, match="encryption status differs") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT
    with pytest.raises(WriterError, match="encryption status differs"):
        append_comment_revision(data, ref, hashlib.sha256(data).hexdigest())


def test_unqualified_encryption_method_is_rejected(tmp_path: Path) -> None:
    source, ref = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="", R=3, aes=False, metadata=False)
    )
    original = source.read_bytes()

    with pytest.raises(InspectionError, match="unqualified encryption method") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.UNSUPPORTED_ENCRYPTION
    with pytest.raises(WriterError, match="unqualified encryption method"):
        append_comment_revision(original, ref, hashlib.sha256(original).hexdigest())


def test_unencrypted_metadata_is_rejected(tmp_path: Path) -> None:
    source, _ = _encrypted(
        tmp_path,
        pikepdf.Encryption(owner="owner", user="", R=4, aes=True, metadata=False),
    )

    with pytest.raises(InspectionError, match="unencrypted metadata"):
        inspect_document(source)


def test_non_standard_security_handler_is_rejected(tmp_path: Path) -> None:
    source, _ = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=4, aes=True))
    data = source.read_bytes()
    assert data.count(b"/Filter /Standard") == 1
    source.write_bytes(re.sub(rb"/Filter /Standard", b"/Filter /Customxy", data))

    with pytest.raises(InspectionError, match="standard security handler"):
        inspect_document(source)


@pytest.mark.parametrize("password", ["reader", "owner"])
def test_password_is_passed_explicitly_through_policy(tmp_path: Path, password: str) -> None:
    source, ref = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="reader", R=6, aes=True)
    )
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    destination = tmp_path / "output.pdf"
    policy = InspectionPolicy(password=password)

    with pytest.raises(InspectionError, match="requires credentials"):
        inspect_document(source)
    assert inspect_document(source, policy).encryption == EncryptionInventory("AESV3", 6)
    publish_comment_probe(
        source, destination, digest, ref, options=PublicationOptions(policy=policy)
    )

    with pikepdf.open(destination, password=password) as pdf:
        assert pdf.pages[0].Contents.read_bytes().endswith(DIAGNOSTIC_COMMENT)
    assert password not in repr(policy)


def test_wrong_password_is_rejected_without_output(tmp_path: Path) -> None:
    source, ref = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="reader", R=4, aes=True)
    )
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    destination = tmp_path / "output.pdf"
    options = PublicationOptions(policy=InspectionPolicy(password="wrong"))

    with pytest.raises(InspectionError) as error:
        publish_comment_probe(source, destination, digest, ref, options=options)
    assert error.value.code == RejectionCode.UNSUPPORTED_ENCRYPTION
    assert not destination.exists()


def test_policy_password_must_be_text() -> None:
    with pytest.raises(ValueError, match="password must be a string"):
        InspectionPolicy(password=b"secret")  # type: ignore[arg-type]  # rejected at runtime


def test_independent_reader_rejects_wrong_password(tmp_path: Path) -> None:
    source, _ = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="reader", R=4, aes=True)
    )

    with pytest.raises(ValueError, match="cannot decrypt"):
        strict_pypdf_reader(source.read_bytes(), "wrong")
