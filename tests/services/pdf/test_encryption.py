import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pikepdf
import pytest

from nvert.services.pdf import (
    Invert,
    TransformPolicy,
    apply_transform,
    inspect_document,
    plan_transform,
)
from nvert.services.pdf.errors import InspectionError, RejectionCode, WriterError
from nvert.services.pdf.publish import PublicationOptions, publish_comment_probe
from nvert.services.pdf.readers import strict_pypdf_reader
from nvert.services.pdf.types import (
    DIAGNOSTIC_COMMENT,
    EncryptionInventory,
    InspectionPolicy,
    ObjectRef,
)
from nvert.services.pdf.writer import append_comment_revision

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


@pytest.mark.parametrize("revision", [4, 6])
def test_owner_password_allows_verified_transform_with_empty_user_password(
    tmp_path: Path, revision: Literal[4, 6]
) -> None:
    source, ref = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=revision))
    original = source.read_bytes()
    destination = tmp_path / "output.pdf"
    inspection = InspectionPolicy(password="owner")
    policy = TransformPolicy(inspection=inspection)

    plan = plan_transform(source, Invert(canvas="preserve"), policy)
    assert not plan.rejected, plan.blockers
    result = apply_transform(
        source, plan, destination, options=PublicationOptions(policy=inspection)
    )

    assert result.status == "complete"
    assert result.verification is not None
    assert result.verification.original_prefix
    assert result.verification.changed_objects == (ref,)
    assert destination.read_bytes().startswith(original)
    with pikepdf.open(destination) as pdf:
        assert pdf.is_encrypted
        assert pdf.pages[0].Contents.read_bytes() == _CONTENT.replace(b"1 0 0 rg", b"0 1 1 rg")


@pytest.mark.parametrize("password", ["reader", "owner"])
def test_transform_rejects_input_requiring_nonempty_password(tmp_path: Path, password: str) -> None:
    source, _ = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="reader", R=6))
    destination = tmp_path / "output.pdf"
    inspection = InspectionPolicy(password=password)
    policy = TransformPolicy(inspection=inspection, allow_partial=True)

    plan = plan_transform(source, Invert(canvas="preserve"), policy)
    result = apply_transform(
        source, plan, destination, options=PublicationOptions(policy=inspection)
    )

    assert [blocker.code for blocker in plan.blockers] == [RejectionCode.UNSUPPORTED_ENCRYPTION]
    assert result.status == "rejected"
    assert not destination.exists()


def test_wrong_password_is_rejected_even_with_empty_user_password(tmp_path: Path) -> None:
    source, _ = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=6))
    policy = TransformPolicy(inspection=InspectionPolicy(password="wrong"))

    with pytest.raises(InspectionError, match="requires credentials") as error:
        plan_transform(source, Invert(canvas="preserve"), policy)

    assert error.value.code == RejectionCode.UNSUPPORTED_ENCRYPTION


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


@pytest.mark.parametrize(
    ("encryption", "expected"),
    [
        (
            pikepdf.Encryption(owner="owner", user="", R=2, aes=False, metadata=False),
            EncryptionInventory("RC4", 2),
        ),
        (
            pikepdf.Encryption(owner="owner", user="", R=3, aes=False, metadata=False),
            EncryptionInventory("RC4", 3),
        ),
        (
            pikepdf.Encryption(owner="owner", user="", R=4, aes=False, metadata=False),
            EncryptionInventory("RC4", 4),
        ),
        (
            pikepdf.Encryption(owner="owner", user="", R=4, aes=True, metadata=False),
            EncryptionInventory("AESV2", 4),
        ),
    ],
)
def test_rc4_and_unencrypted_metadata_are_edited_with_the_document_key(
    tmp_path: Path, encryption: pikepdf.Encryption, expected: EncryptionInventory
) -> None:
    source, ref = _encrypted(tmp_path, encryption)
    original = source.read_bytes()
    destination = tmp_path / "output.pdf"

    assert inspect_document(source).encryption == expected
    publish_comment_probe(source, destination, hashlib.sha256(original).hexdigest(), ref)

    output = destination.read_bytes()
    assert output.startswith(original)
    assert DIAGNOSTIC_COMMENT.strip() not in output[len(original) :]
    with pikepdf.open(destination) as pdf:
        assert expected.revision == pdf.encryption.R
        assert pdf.pages[0].Contents.read_bytes().endswith(DIAGNOSTIC_COMMENT)


@pytest.mark.parametrize("revision", [2, 3, 4])
def test_rc4_documents_are_inverted_and_verified(
    tmp_path: Path, revision: Literal[2, 3, 4]
) -> None:
    source, _ = _encrypted(
        tmp_path, pikepdf.Encryption(owner="owner", user="", R=revision, aes=False, metadata=False)
    )
    destination = tmp_path / "output.pdf"

    plan = plan_transform(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    result = apply_transform(source, plan, destination)

    assert result.status == "complete"
    with pikepdf.open(destination) as pdf:
        assert pdf.pages[0].Contents.read_bytes() == _CONTENT.replace(b"1 0 0 rg", b"0 1 1 rg")


def test_a_consistently_renamed_crypt_filter_is_qualified(tmp_path: Path) -> None:
    source, _ = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=6, aes=True))
    data = source.read_bytes()
    source.write_bytes(data.replace(b"/StdCF", b"/AnyCF"))

    assert inspect_document(source).encryption == EncryptionInventory("AESV3", 6)


def test_different_stream_and_string_filters_are_rejected(tmp_path: Path) -> None:
    source, _ = _encrypted(tmp_path, pikepdf.Encryption(owner="owner", user="", R=6, aes=True))
    data = source.read_bytes()
    marker = re.search(rb"/StrF\s*/StdCF", data)
    assert marker is not None
    source.write_bytes(data.replace(marker.group(), marker.group().replace(b"/StdCF", b"/AnyCF")))

    with pytest.raises(InspectionError, match="unqualified encryption method") as error:
        inspect_document(source)
    assert error.value.code == RejectionCode.UNSUPPORTED_ENCRYPTION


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
