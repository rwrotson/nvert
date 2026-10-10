import hashlib
import os
from collections.abc import Callable
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf_v2 import publish
from nvert.services.pdf_v2.publish import PublicationError, publish_comment_probe
from nvert.services.pdf_v2.types import ObjectRef
from nvert.services.pdf_v2.verify import VerificationError


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _content_ref(path: Path) -> ObjectRef:
    with pikepdf.open(path) as pdf:
        return ObjectRef(*pdf.pages[0].Contents.objgen)


def test_noop_publication_is_byte_identical(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "copy.pdf"

    result = publish_comment_probe(source, destination, _hash(source), None)

    assert result.unchanged
    assert result.input_sha256 == result.output_sha256
    assert destination.read_bytes() == source.read_bytes()


def test_probe_publication_is_verified(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "probe.pdf"

    result = publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert not result.unchanged
    assert destination.read_bytes().startswith(source.read_bytes())
    assert _hash(destination) == result.output_sha256


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_rejects_input_alias(make_pdf: Callable[..., Path], tmp_path: Path, alias: str) -> None:
    source = make_pdf()
    destination = source if alias == "same" else tmp_path / "alias.pdf"
    if alias == "symlink":
        destination.symlink_to(source)
    elif alias == "hardlink":
        os.link(source, destination)

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None, overwrite=True)

    assert error.value.code == "OUTPUT_COLLISION"
    assert source.is_file()


def test_rejects_existing_output(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    destination = tmp_path / "existing.pdf"
    destination.write_bytes(b"existing")

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.read_bytes() == b"existing"


def test_explicit_overwrite_replaces_output(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "existing.pdf"
    destination.write_bytes(b"existing")

    publish_comment_probe(source, destination, _hash(source), None, overwrite=True)

    assert destination.read_bytes() == source.read_bytes()


def test_rejects_changed_source(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, "0" * 64, None)

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_verification_failure_leaves_no_output(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def fail_verification(source_bytes: bytes, candidate: bytes, edited: ObjectRef) -> None:
        raise VerificationError("forced failure")

    monkeypatch.setattr(publish, "verify_comment_candidate", fail_verification)
    with pytest.raises(VerificationError, match="forced failure"):
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_changed_source_during_verification_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def change_source(source_bytes: bytes, candidate: bytes, edited: ObjectRef) -> None:
        source.write_bytes(source_bytes + b"% changed\n")

    monkeypatch.setattr(publish, "verify_comment_candidate", change_source)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_output_created_during_verification_is_not_overwritten(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def create_output(source_bytes: bytes, candidate: bytes, edited: ObjectRef) -> None:
        destination.write_bytes(b"other writer")

    monkeypatch.setattr(publish, "verify_comment_candidate", create_output)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.read_bytes() == b"other writer"


def test_write_failure_cleans_temporary_output(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"

    def fail_link(source_path: Path, destination_path: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_IO"
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))
