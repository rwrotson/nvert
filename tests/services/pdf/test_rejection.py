import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf import Invert, apply_transform, inspect_document, plan_transform
from nvert.services.pdf.annotations import _unlocked
from nvert.services.pdf.errors import (
    InspectionError,
    RejectionCode,
    WriterError,
)
from nvert.services.pdf.publish import publish_comment_probe, publish_content_revision
from nvert.services.pdf.report import transform_report
from nvert.services.pdf.types import ObjectRef, ObjectRevision, SignatureInventory
from nvert.services.pdf.writer import append_comment_revision


@pytest.mark.parametrize(
    ("certify", "lock", "expected"),
    [
        (False, False, SignatureInventory(1, None, locked_fields=False)),
        (True, False, SignatureInventory(1, 1, locked_fields=False)),
        (False, True, SignatureInventory(1, None, locked_fields=True)),
    ],
)
def test_signed_input_is_published_after_its_signed_revision(
    make_pdf: Callable[..., Path],
    certify: bool,
    lock: bool,
    expected: SignatureInventory,
    sign_pdf: Callable[..., bytes],
) -> None:
    source = make_pdf(b"1 0 0 rg 0 0 20 20 re f\n")
    source.write_bytes(sign_pdf(source.read_bytes(), certify=certify, lock=lock))
    original = source.read_bytes()
    destination = source.with_name("signed-output.pdf")

    inventory = inspect_document(source)
    plan = plan_transform(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    result = apply_transform(source, plan, destination)

    assert inventory.signed
    assert inventory.signatures == expected
    assert result.status == "complete"
    assert destination.read_bytes().startswith(original)
    report = transform_report(inventory, plan, result)
    assert report["signatures"] == asdict(expected)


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
@pytest.mark.parametrize("organization", ["xref_stream"])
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


@pytest.mark.parametrize("revision", ["first", "last"])
def test_small_classic_trailer_size_allocates_after_every_listed_object(
    make_pdf: Callable[..., Path], tmp_path: Path, revision: str
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    with pikepdf.open(source) as pdf:
        ref = ObjectRef(*pdf.pages[0].Contents.objgen)
    original = source.read_bytes()
    updated = append_comment_revision(original, ref, hashlib.sha256(original).hexdigest())
    declarations = list(re.finditer(rb"/Size (\d+)", updated))
    target = declarations[0] if revision == "first" else declarations[-1]
    start, end = target.span(1)
    small = updated[:start] + b"0" * (end - start) + updated[end:]
    source.write_bytes(small)

    inspect_document(source)
    # The default inversion paints a canvas stream, a new object numbered after the input's.
    destination = tmp_path / "output.pdf"
    plan = plan_transform(source, Invert())
    assert not plan.rejected, plan.blockers
    assert apply_transform(source, plan, destination).status == "complete"
    output = destination.read_bytes()

    with pikepdf.open(BytesIO(small)) as before, pikepdf.open(BytesIO(output)) as after:
        existing = {item.objgen[0] for item in before.objects if item.is_indirect}
        added = {item.objgen[0] for item in after.objects if item.is_indirect} - existing
        assert added
        assert min(added) > max(existing)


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


def test_field_locks_refuse_widget_color_revisions() -> None:
    widget = ObjectRevision(ObjectRef(5, 0), (("/MK", b"<< /BG [1] >>"),))
    other = ObjectRevision(ObjectRef(6, 0), (("/C", b"[1 0 0]"),))

    with pytest.raises(ValueError, match="locks form field"):
        _unlocked(widget, locked=True)
    assert _unlocked(widget, locked=False) is widget
    assert _unlocked(other, locked=True) is other
    assert _unlocked(None, locked=True) is None
