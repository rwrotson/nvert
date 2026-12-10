import errno
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Callable, Iterator
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, final, override

import pikepdf
import pytest
from pyhanko.pdf_utils.reader import PdfFileReader

from nvert.services.pdf import Invert, inspect, plan_bytes, publish, writer
from nvert.services.pdf.errors import (
    PatchError,
    PublicationError,
    RejectionCode,
    VerificationError,
    WriterError,
)
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.publish import (
    PublicationOptions,
    PublicationResult,
    publish_comment_probe,
    publish_content_batch_revision,
    publish_content_revision,
)
from nvert.services.pdf.report import publish_reported_transform
from nvert.services.pdf.types import (
    ContentPatch,
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    SourceSpan,
)
from nvert.services.pdf.verify import verify_content_batch_candidate
from nvert.services.pdf.writer import append_content_batch_revision

_PAGE_LIMIT = InspectionPolicy().max_page_content_bytes


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _content_ref(path: Path) -> ObjectRef:
    with pikepdf.open(path) as pdf:
        return ObjectRef(*pdf.pages[0].Contents.objgen)


def _stream_revision(ref: ObjectRef, content: bytes) -> ContentRevision:
    patch = ContentPatch(
        source=SourceSpan(ref, 0, 1, "test_operand", hashlib.sha256(content[:1]).hexdigest()),
        replacement=b"0",
    )
    return ContentRevision(ref, hashlib.sha256(content).hexdigest(), (patch,))


def _revision(path: Path, content: bytes) -> ContentRevision:
    return _stream_revision(_content_ref(path), content)


def test_content_revision_publication_is_verified(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content)
    destination = tmp_path / "patched.pdf"

    result = publish_content_revision(
        source, destination, _hash(source), _revision(source, content)
    )

    assert not result.unchanged
    assert destination.read_bytes().startswith(source.read_bytes())
    assert _hash(destination) == result.output_sha256
    with pikepdf.open(destination) as pdf:
        assert pdf.pages[0].Contents.read_bytes() == b"0 0 0 rg\n"


@pytest.mark.parametrize(
    "publish_noop",
    [publish_comment_probe, publish_content_revision, publish_content_batch_revision],
)
def test_noop_publication_enforces_output_byte_limit(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    publish_noop: Callable[..., PublicationResult],
) -> None:
    source = make_pdf(b"1 0 0 rg\n")
    original = source.read_bytes()
    digest = _hash(source)
    destination = tmp_path / "copy.pdf"
    limits = InspectionPolicy(max_input_bytes=len(original), max_output_bytes=len(original))

    result = publish_noop(
        source, destination, digest, None, options=PublicationOptions(policy=limits)
    )

    assert result.unchanged
    assert result.input_sha256 == result.output_sha256 == digest
    assert destination.read_bytes() == original

    def reject_staging(*_args: object) -> None:
        pytest.fail("oversized candidate reached staging")

    previous = b"previous output"
    destination.write_bytes(previous)
    monkeypatch.setattr(publish, "_allocate_temporary", reject_staging)
    below = PublicationOptions(
        policy=replace(limits, max_output_bytes=len(original) - 1), overwrite=True
    )
    with pytest.raises(PublicationError, match="candidate exceeds output byte limit") as caught:
        publish_noop(source, destination, digest, None, options=below)

    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    assert destination.read_bytes() == previous


def test_excessive_lzw_resets_leave_no_published_output(tmp_path: Path) -> None:
    content = b"1 0 0 rg\n"
    codes = [*([256] * 1025), *content, 257]
    bits = "".join(f"{code:09b}" for code in codes)
    encoded = int(bits.ljust((len(bits) + 7) // 8 * 8, "0"), 2).to_bytes(
        (len(bits) + 7) // 8, "big"
    )
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    stream = pikepdf.Stream(pdf, b"")
    stream.write(encoded, filter=pikepdf.Name.LZWDecode)
    page.Contents = stream
    source = tmp_path / "excessive-lzw.pdf"
    destination = tmp_path / "output.pdf"
    pdf.save(source, compress_streams=False)

    with pytest.raises(WriterError, match="LZW clear-code limit exceeded") as caught:
        publish_content_revision(
            source,
            destination,
            _hash(source),
            _stream_revision(_content_ref(source), content),
        )
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT

    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_oversized_patch_leaves_no_published_output(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content)
    destination = tmp_path / "oversized.pdf"
    revision = _revision(source, content)
    oversized = replace(
        revision,
        patches=(replace(revision.patches[0], replacement=b"0" * _PAGE_LIMIT),),
    )

    with pytest.raises(PatchError) as caught:
        publish_content_revision(source, destination, _hash(source), oversized)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    with pytest.raises(VerificationError) as verified:
        verify_content_batch_candidate(source.read_bytes(), source.read_bytes(), (oversized,))
    assert verified.value.code == RejectionCode.RESOURCE_LIMIT

    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_comment_probe_rejects_content_at_output_limit(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b" " * _PAGE_LIMIT)
    destination = tmp_path / "comment.pdf"

    with pytest.raises(PatchError) as caught:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT

    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_revision_output_limit_rejects_before_publication(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    ref = _content_ref(source)
    digest = _hash(source)
    candidate = writer.append_comment_revision(source.read_bytes(), ref, digest)
    destination = tmp_path / "bounded.pdf"
    below = PublicationOptions(policy=InspectionPolicy(max_output_bytes=len(candidate) - 1))

    with pytest.raises(WriterError, match="revision output") as caught:
        publish_comment_probe(source, destination, digest, ref, options=below)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))

    exact = PublicationOptions(policy=InspectionPolicy(max_output_bytes=len(candidate)))
    result = publish_comment_probe(source, destination, digest, ref, options=exact)
    assert not result.unchanged
    assert len(destination.read_bytes()) == len(candidate)
    assert destination.read_bytes().startswith(source.read_bytes())


def test_reported_transform_uses_output_byte_limit(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"0.25 g 0 0 100 100 re f")
    original = source.read_bytes()
    inventory = inspect_bytes(original)
    plan = plan_bytes(original, Invert())
    candidate = append_content_batch_revision(
        original,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
        object_revisions=plan.object_revisions,
    )
    assert len(candidate) > len(original)
    destination = tmp_path / "bounded.pdf"
    report_path = tmp_path / "bounded.json"
    limits = InspectionPolicy(max_input_bytes=len(original), max_output_bytes=len(candidate))
    below = PublicationOptions(policy=replace(limits, max_output_bytes=len(candidate) - 1))

    with pytest.raises(WriterError, match="revision output") as caught:
        publish_reported_transform(source, destination, report_path, inventory, plan, options=below)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    assert not destination.exists()
    assert not report_path.exists()

    result = publish_reported_transform(
        source, destination, report_path, inventory, plan, options=PublicationOptions(policy=limits)
    )

    assert result.status == "complete"
    assert len(destination.read_bytes()) == len(candidate)
    output = inspect_bytes(destination.read_bytes())
    payload = json.loads(report_path.read_text())
    assert payload["output_sha256"] == output.input_sha256
    assert payload["effective_versions"]["output"] == output.effective_version
    assert payload["document_id"]["output"] == list(output.document_id or ())
    assert payload["linearization"]["output"] == output.linearized


@pytest.mark.parametrize("changed", [False, True])
def test_reported_transform_inspects_each_distinct_snapshot_once(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, changed: bool
) -> None:
    source = make_pdf(b".25 g 0 0 100 100 re f" if changed else b"")
    original = source.read_bytes()
    limits = InspectionPolicy(max_input_bytes=len(original))
    inventory = inspect_bytes(original, limits)
    plan = plan_bytes(original, Invert(canvas="preserve"))
    assert plan.unchanged is not changed
    inspect_stream = inspect._inspect_stream
    calls: list[tuple[bytes, InspectionPolicy]] = []

    def record(stream: BytesIO, size: int, policy: InspectionPolicy) -> DocumentInventory:
        calls.append((stream.getvalue(), policy))
        return inspect_stream(stream, size, policy)

    monkeypatch.setattr(inspect, "_inspect_stream", record)
    destination = tmp_path / "output.pdf"
    report_path = tmp_path / "output.json"
    result = publish_reported_transform(
        source, destination, report_path, inventory, plan, options=PublicationOptions(policy=limits)
    )

    candidate = destination.read_bytes()
    assert result.status == ("complete" if changed else "unchanged")
    assert (candidate != original) is changed
    assert calls == [(original, limits)] + (
        [(candidate, replace(limits, max_input_bytes=limits.max_output_bytes))] if changed else []
    )
    assert json.loads(report_path.read_text())["output_sha256"] == _hash(destination)


def test_reported_transform_uses_publication_source_inventory(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b".25 g 0 0 100 100 re f")
    other = tmp_path / "other.pdf"
    with pikepdf.open(make_pdf(b"", name="blank.pdf")) as pdf:
        pdf.save(other, min_version="1.7", linearize=True, static_id=True)
    inventory = inspect_bytes(source.read_bytes())
    other_inventory = inspect_bytes(other.read_bytes())
    assert other_inventory.effective_version != inventory.effective_version
    assert other_inventory.document_id != inventory.document_id
    assert other_inventory.linearized != inventory.linearized
    assert inventory.document_id is not None
    plan = plan_bytes(source.read_bytes(), Invert(canvas="preserve"))
    destination = tmp_path / "output.pdf"
    report_path = tmp_path / "output.json"

    result = publish_reported_transform(source, destination, report_path, other_inventory, plan)

    assert result.status == "complete"
    assert result.publication is not None
    payload = json.loads(report_path.read_text())
    assert payload["input_sha256"] == result.publication.input_sha256 == inventory.input_sha256
    assert payload["effective_versions"]["input"] == inventory.effective_version
    assert payload["document_id"]["input"] == list(inventory.document_id)
    assert payload["linearization"]["input"] == inventory.linearized


def test_rejected_reported_transform_preserves_existing_outputs(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f")
    original = source.read_bytes()
    plan = plan_bytes(original, Invert())
    assert plan.rejected
    destination = make_pdf(b"", name="output.pdf")
    previous_pdf = destination.read_bytes()
    report_path = tmp_path / "output.json"
    previous_report = b'{"previous": true}\n'
    report_path.write_bytes(previous_report)
    entries = set(tmp_path.iterdir())

    result = publish_reported_transform(
        source,
        destination,
        report_path,
        inspect_bytes(original),
        plan,
        options=PublicationOptions(overwrite=True),
    )

    assert result.status == "rejected"
    assert result.plan is plan
    assert result.publication is None
    assert result.verification is None
    assert destination.read_bytes() == previous_pdf
    assert report_path.read_bytes() == previous_report
    assert set(tmp_path.iterdir()) == entries


def test_identity_patch_publishes_byte_identical_copy(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content)
    destination = tmp_path / "identity.pdf"
    revision = _revision(source, content)
    identity_patch = replace(revision.patches[0], replacement=b"1")
    identity_revision = replace(revision, patches=(identity_patch,))

    result = publish_content_revision(source, destination, _hash(source), identity_revision)

    assert result.unchanged
    assert result.input_sha256 == result.output_sha256
    assert destination.read_bytes() == source.read_bytes()


def test_content_revision_verification_failure_leaves_no_output(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content)
    destination = tmp_path / "rejected.pdf"

    def fail_verification(*_args: object, **_options: object) -> None:
        raise VerificationError("forced failure", check="document")

    monkeypatch.setattr(publish, "verify_content_batch_candidate", fail_verification)
    with pytest.raises(VerificationError, match="forced failure"):
        publish_content_revision(source, destination, _hash(source), _revision(source, content))

    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_content_revision_rejects_source_change_after_verification(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"1 0 0 rg\n"
    source = make_pdf(content)
    destination = tmp_path / "rejected.pdf"

    def change_source(*_args: object, **_options: object) -> None:
        source.write_bytes(source.read_bytes() + b"% changed\n")

    monkeypatch.setattr(publish, "verify_content_batch_candidate", change_source)
    with pytest.raises(PublicationError) as error:
        publish_content_revision(source, destination, _hash(source), _revision(source, content))

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_multi_stream_publication_is_atomic(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    first_content = b"1 0 0 rg\n"
    second_content = b"1 0 0 RG\n"
    path = make_pdf(first_content)
    source = tmp_path / "two-streams.pdf"
    with pikepdf.open(path) as pdf:
        first = pdf.pages[0].Contents
        second = pikepdf.Stream(pdf, second_content)
        pdf.pages[0].Contents = pikepdf.Array([first, second])
        pdf.save(source)
    with pikepdf.open(source) as pdf:
        first_ref, second_ref = (ObjectRef(*item.objgen) for item in pdf.pages[0].Contents)
    revisions = (
        _stream_revision(first_ref, first_content),
        _stream_revision(second_ref, second_content),
    )
    destination = tmp_path / "multi-output.pdf"

    result = publish_content_batch_revision(source, destination, _hash(source), revisions)

    assert not result.unchanged
    assert destination.read_bytes().startswith(source.read_bytes())
    assert PdfFileReader(BytesIO(destination.read_bytes()), strict=True).total_revisions == 2
    with pikepdf.open(destination) as pdf:
        assert [item.read_bytes() for item in pdf.pages[0].Contents] == [
            b"0 0 0 rg\n",
            b"0 0 0 RG\n",
        ]
    rejected = tmp_path / "rejected-multi.pdf"
    stale_second = ContentRevision(second_ref, "0" * 64, revisions[1].patches)
    with pytest.raises(PatchError, match="decoded stream hash changed"):
        publish_content_batch_revision(
            source, rejected, _hash(source), (revisions[0], stale_second)
        )
    assert not rejected.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_page_output_limit_rejects_multi_stream_growth(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_content = b" " * (_PAGE_LIMIT - 64)
    second_content = b" " * 64
    source = tmp_path / "full-page.pdf"
    with pikepdf.open(make_pdf(first_content)) as pdf:
        first = pdf.pages[0].Contents
        pdf.pages[0].Contents = pikepdf.Array([first, pikepdf.Stream(pdf, second_content)])
        pdf.save(source)
    with pikepdf.open(source) as pdf:
        first_ref = ObjectRef(*pdf.pages[0].Contents[0].objgen)
    insertion = ContentPatch(
        SourceSpan(first_ref, 0, 0, "test_insertion", hashlib.sha256(b"").hexdigest()), b" "
    )
    revision = ContentRevision(first_ref, hashlib.sha256(first_content).hexdigest(), (insertion,))
    destination = tmp_path / "oversized-page.pdf"

    with pytest.raises(WriterError, match="page content output") as caught:
        publish_content_batch_revision(source, destination, _hash(source), (revision,))
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    with pytest.raises(WriterError, match="page content output") as caught:
        publish_comment_probe(source, destination, _hash(source), first_ref)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))

    replacement = ContentPatch(
        SourceSpan(first_ref, 0, 1, "test_replacement", hashlib.sha256(b" ").hexdigest()),
        b"\n",
    )
    at_limit = replace(revision, patches=(replacement,))
    exact_destination = tmp_path / "exact-page.pdf"
    result = publish_content_batch_revision(source, exact_destination, _hash(source), (at_limit,))
    assert not result.unchanged

    monkeypatch.setattr(writer, "check_decoded_page_output", lambda *_args, **_options: None)
    original = source.read_bytes()
    candidate = append_content_batch_revision(
        original, hashlib.sha256(original).hexdigest(), (revision,)
    )
    with pytest.raises(VerificationError) as verified:
        verify_content_batch_candidate(original, candidate, (revision,))
    assert verified.value.code == RejectionCode.RESOURCE_LIMIT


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
    original = source.read_bytes()
    destination = source if alias == "same" else tmp_path / "alias.pdf"
    if alias == "symlink":
        destination.symlink_to(source)
    elif alias == "hardlink":
        os.link(source, destination)

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(
            source, destination, _hash(source), None, options=PublicationOptions(overwrite=True)
        )

    assert error.value.code == "OUTPUT_COLLISION"
    assert source.read_bytes() == destination.read_bytes() == original


def test_rejects_existing_output(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    destination = tmp_path / "existing.pdf"
    destination.write_bytes(b"existing")

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.read_bytes() == b"existing"


@pytest.mark.parametrize("overwrite", [False, True])
def test_missing_source_takes_precedence_over_existing_output(
    tmp_path: Path, *, overwrite: bool
) -> None:
    source = tmp_path / "missing.pdf"
    destination = tmp_path / "existing.pdf"
    destination.write_bytes(b"existing")

    with pytest.raises(PublicationError, match="cannot open input") as error:
        publish_comment_probe(
            source, destination, "0" * 64, None, options=PublicationOptions(overwrite=overwrite)
        )

    assert error.value.code == RejectionCode.INPUT_IO
    assert destination.read_bytes() == b"existing"


def test_explicit_overwrite_replaces_output(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "existing.pdf"
    destination.write_bytes(b"existing")

    publish_comment_probe(
        source, destination, _hash(source), None, options=PublicationOptions(overwrite=True)
    )

    assert destination.read_bytes() == source.read_bytes()


def test_rejects_changed_source(make_pdf: Callable[..., Path], tmp_path: Path) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, "0" * 64, None)

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_publication_rejects_oversized_source_before_loading_it(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    with source.open("r+b") as stream:
        stream.truncate(InspectionPolicy().max_input_bytes + 1)

    with pytest.raises(PublicationError, match="byte limit") as error:
        publish_comment_probe(source, destination, "0" * 64, None)

    assert error.value.code == "RESOURCE_LIMIT"
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_publication_rejects_nonregular_input_before_open(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "input"
    if kind == "directory":
        source.mkdir()
    else:
        os.mkfifo(source)
    destination = tmp_path / "output.pdf"

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, "0" * 64, None)

    assert error.value.code == RejectionCode.INPUT_IO
    assert not destination.exists()


def test_publication_accepts_symlink_to_regular_input(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    alias = tmp_path / "alias.pdf"
    alias.symlink_to(source)
    destination = tmp_path / "output.pdf"

    publish_comment_probe(alias, destination, _hash(source), None)

    assert destination.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("grow_on_fstat", [1, 2], ids=["on-open", "before-read"])
def test_publication_rejects_source_growth_during_initial_read(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    grow_on_fstat: int,
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    original = source.read_bytes()
    inode = source.stat().st_ino
    real_fstat = os.fstat
    source_stats = 0

    def grow_after_fstat(descriptor: int) -> os.stat_result:
        nonlocal source_stats
        state = real_fstat(descriptor)
        if state.st_ino == inode:
            source_stats += 1
            if source_stats == grow_on_fstat:
                with source.open("ab") as stream:
                    stream.write(b"xx")
        return state

    options = PublicationOptions(policy=InspectionPolicy(max_input_bytes=len(original) + 1))
    monkeypatch.setattr(os, "fstat", grow_after_fstat)
    with pytest.raises(PublicationError, match="byte limit") as error:
        publish_comment_probe(
            source, destination, hashlib.sha256(original).hexdigest(), None, options=options
        )

    assert source.read_bytes() == original + b"xx"
    assert error.value.code == "RESOURCE_LIMIT"
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_verification_failure_leaves_no_output(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def fail_verification(
        source_bytes: bytes, candidate: bytes, edited: ObjectRef, **_options: object
    ) -> None:
        raise VerificationError("forced failure", check="document")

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

    def change_source(
        source_bytes: bytes, candidate: bytes, edited: ObjectRef, **_options: object
    ) -> None:
        source.write_bytes(source_bytes + b"% changed\n")

    monkeypatch.setattr(publish, "verify_comment_candidate", change_source)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_replaced_source_with_identical_bytes_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"
    original = source.read_bytes()

    def replace_source(*_args: object, **_options: object) -> None:
        replacement = tmp_path / "replacement.pdf"
        replacement.write_bytes(original)
        os.replace(replacement, source)

    monkeypatch.setattr(publish, "verify_comment_candidate", replace_source)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "SOURCE_CHANGED"
    assert source.read_bytes() == original
    assert not destination.exists()


def test_publication_inspects_original_snapshot_after_path_replacement(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"
    original = source.read_bytes()

    def inspect_snapshot(snapshot: bytes, policy: InspectionPolicy) -> DocumentInventory:
        assert snapshot == original
        replacement = tmp_path / "replacement.pdf"
        replacement.write_bytes(original)
        os.replace(replacement, source)
        return inspect_bytes(snapshot, policy)

    monkeypatch.setattr(publish, "inspect_bytes", inspect_snapshot)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


def test_removed_source_during_verification_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"
    destination.write_bytes(b"existing")

    def remove_source(*_args: object, **_options: object) -> None:
        source.unlink()

    monkeypatch.setattr(publish, "verify_comment_candidate", remove_source)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(
            source,
            destination,
            _hash(source),
            _content_ref(source),
            options=PublicationOptions(overwrite=True),
        )

    assert error.value.code == "SOURCE_CHANGED"
    assert destination.read_bytes() == b"existing"


def test_source_metadata_change_during_verification_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def change_source_timestamp(*_args: object, **_options: object) -> None:
        state = source.stat()
        os.utime(source, ns=(state.st_atime_ns, state.st_mtime_ns + 2_000_000_000))

    monkeypatch.setattr(publish, "verify_comment_candidate", change_source_timestamp)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "SOURCE_CHANGED"
    assert not destination.exists()


@pytest.mark.parametrize(
    ("mutation", "code"),
    [("source", "SOURCE_CHANGED"), ("destination", "OUTPUT_COLLISION")],
)
def test_change_during_temporary_write_is_rejected(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    code: str,
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"
    original_fsync = os.fsync

    def mutate_after_fsync(descriptor: int) -> None:
        original_fsync(descriptor)
        if mutation == "source":
            source.write_bytes(source.read_bytes() + b"% changed\n")
        else:
            destination.symlink_to(source)

    monkeypatch.setattr(os, "fsync", mutate_after_fsync)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == code
    assert not list(tmp_path.glob(".nvert-*.tmp"))
    if mutation == "source":
        assert not destination.exists()
    else:
        assert os.path.samefile(source, destination)


def test_output_directory_swap_during_temporary_write_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    original_directory = tmp_path / "original"
    replacement_directory = tmp_path / "replacement"
    original_directory.mkdir()
    replacement_directory.mkdir()
    selected_directory = tmp_path / "selected"
    selected_directory.symlink_to(original_directory, target_is_directory=True)
    destination = selected_directory / "output.pdf"
    original_fsync = os.fsync

    def swap_directory(descriptor: int) -> None:
        original_fsync(descriptor)
        selected_directory.unlink()
        selected_directory.symlink_to(replacement_directory, target_is_directory=True)

    monkeypatch.setattr(os, "fsync", swap_directory)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_CHANGED"
    assert not list(original_directory.iterdir())
    assert not list(replacement_directory.iterdir())


def test_output_directory_swap_before_temporary_write_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    original_directory = tmp_path / "original"
    replacement_directory = tmp_path / "replacement"
    original_directory.mkdir()
    replacement_directory.mkdir()
    selected_directory = tmp_path / "selected"
    selected_directory.symlink_to(original_directory, target_is_directory=True)
    destination = selected_directory / "output.pdf"

    def swap_during_inspection(snapshot: bytes, policy: InspectionPolicy) -> DocumentInventory:
        selected_directory.unlink()
        selected_directory.symlink_to(replacement_directory, target_is_directory=True)
        return inspect_bytes(snapshot, policy)

    monkeypatch.setattr(publish, "inspect_bytes", swap_during_inspection)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_CHANGED"
    assert not list(original_directory.iterdir())
    assert not list(replacement_directory.iterdir())


def test_output_created_during_verification_is_not_overwritten(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf(b"0 0 10 10 re f\n")
    destination = tmp_path / "output.pdf"

    def create_output(
        source_bytes: bytes, candidate: bytes, edited: ObjectRef, **_options: object
    ) -> None:
        destination.write_bytes(b"other writer")

    monkeypatch.setattr(publish, "verify_comment_candidate", create_output)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), _content_ref(source))

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.read_bytes() == b"other writer"


def test_dangling_symlink_output_is_reported_as_existing(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    destination.symlink_to(tmp_path / "missing.pdf")

    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.is_symlink()
    assert not (tmp_path / "missing.pdf").exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_overwrite_replaces_dangling_symlink_output(
    make_pdf: Callable[..., Path], tmp_path: Path
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    destination.symlink_to(tmp_path / "missing.pdf")

    publish_comment_probe(
        source, destination, _hash(source), None, options=PublicationOptions(overwrite=True)
    )

    assert not destination.is_symlink()
    assert destination.read_bytes() == source.read_bytes()


def test_output_created_before_link_is_reported_as_existing(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    link = os.link

    def racing_link(
        source_path: str, destination_path: str, *, src_dir_fd: int, dst_dir_fd: int
    ) -> None:
        destination.write_bytes(b"other writer")
        link(source_path, destination_path, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "link", racing_link)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_EXISTS"
    assert destination.read_bytes() == b"other writer"
    assert not list(tmp_path.glob(".nvert-*.tmp"))


@pytest.mark.parametrize("operation", ["rename", "replace", "collision"])
def test_windows_publication_commits_synced_staged_bytes(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    monkeypatch.setattr(publish, "_WINDOWS", True)
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    data = source.read_bytes()
    overwrite = operation == "replace"
    if overwrite:
        destination.write_bytes(b"previous output")
    real_fsync, real_replace = os.fsync, os.replace
    synced: list[os.stat_result] = []
    commits: list[str] = []

    def sync(fd: int) -> None:
        synced.append(os.fstat(fd))
        real_fsync(fd)

    def commit(staged: Path, target: Path, *, replace_existing: bool) -> None:
        assert staged.parent == target.parent == tmp_path.resolve()
        assert os.path.samestat(synced[0], staged.stat())
        assert staged.read_bytes() == data
        commits.append("replace" if replace_existing else "rename")
        if operation == "collision":
            target.write_bytes(b"other writer")
            raise FileExistsError
        assert target.exists() == replace_existing
        real_replace(staged, target)

    def rename_without_overwrite(staged: Path, target: Path) -> None:
        commit(staged, target, replace_existing=False)

    def replace_output(
        staged: Path, target: Path, *, src_dir_fd: int | None, dst_dir_fd: int | None
    ) -> None:
        assert src_dir_fd is dst_dir_fd is None
        commit(staged, target, replace_existing=True)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "rename", rename_without_overwrite)
    monkeypatch.setattr(os, "replace", replace_output)
    options = PublicationOptions(overwrite=overwrite)
    if operation == "collision":
        with pytest.raises(PublicationError) as error:
            publish_comment_probe(source, destination, _hash(source), None, options=options)
        assert error.value.code == RejectionCode.OUTPUT_EXISTS
        assert destination.read_bytes() == b"other writer"
    else:
        publish_comment_probe(source, destination, _hash(source), None, options=options)
        assert destination.read_bytes() == data
    assert commits == ["replace" if overwrite else "rename"]
    assert len(synced) == 1
    assert not list(tmp_path.glob(".nvert-*.tmp"))
    assert not list(tmp_path.glob(".nvert-*.bak"))


def test_windows_publication_leaves_replaced_staging_entry_untouched(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    other = tmp_path / "other.pdf"
    other.write_bytes(b"other writer")
    stage_bytes = publish._stage_bytes

    def replace_staging_entry(descriptor: int, candidate: bytes) -> os.stat_result:
        state = stage_bytes(descriptor, candidate)
        (staged,) = tmp_path.glob(".nvert-*.tmp")
        other.replace(staged)
        return state

    monkeypatch.setattr(publish, "_WINDOWS", True)
    monkeypatch.setattr(publish, "_stage_bytes", replace_staging_entry)

    with pytest.raises(PublicationError, match="temporary output changed") as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == RejectionCode.OUTPUT_CHANGED
    (staged,) = tmp_path.glob(".nvert-*.tmp")
    assert staged.read_bytes() == b"other writer"
    assert not destination.exists()


def test_windows_cleanup_leaves_replacement_directory_untouched(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    parent = tmp_path / "out"
    moved = tmp_path / "moved"
    parent.mkdir()
    destination = parent / "output.pdf"
    stage_bytes = publish._stage_bytes

    def replace_parent(descriptor: int, candidate: bytes) -> os.stat_result:
        state = stage_bytes(descriptor, candidate)
        (staged,) = parent.glob(".nvert-*.tmp")
        parent.rename(moved)
        parent.mkdir()
        staged.write_bytes(b"other writer")
        return state

    monkeypatch.setattr(publish, "_WINDOWS", True)
    monkeypatch.setattr(publish, "_stage_bytes", replace_parent)

    with pytest.raises(PublicationError, match="output directory changed") as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == RejectionCode.OUTPUT_CHANGED
    (staged,) = parent.iterdir()
    assert staged.read_bytes() == b"other writer"
    assert (moved / staged.name).read_bytes() == source.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="POSIX opens a directory descriptor")
def test_directory_descriptor_is_closed_if_initial_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fstat = os.fstat
    descriptors: list[int] = []

    def fail_stat(descriptor: int) -> os.stat_result:
        descriptors.append(descriptor)
        raise OSError(errno.EIO, "cannot stat directory")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fail_stat)
        with pytest.raises(OSError, match="cannot stat directory"):
            publish._PublicationDirectory.open(tmp_path)

    (descriptor,) = descriptors
    with pytest.raises(OSError, match=rf"\[Errno {errno.EBADF}\]"):
        real_fstat(descriptor)


def test_write_failure_cleans_temporary_output(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"

    def fail_link(source_path: str, destination_path: str, **_kwargs: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == "OUTPUT_IO"
    assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


@pytest.mark.parametrize("overwrite", [False, True])
def test_corrupted_temporary_output_is_not_published(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overwrite: bool,
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    if overwrite:
        destination.write_bytes(b"previous output")
    original_fsync = os.fsync

    def corrupt_after_fsync(descriptor: int) -> None:
        original_fsync(descriptor)
        with os.fdopen(os.dup(descriptor), "r+b", buffering=0) as temporary:
            temporary.seek(0)
            temporary.write(b"X")

    monkeypatch.setattr(os, "fsync", corrupt_after_fsync)
    with pytest.raises(PublicationError, match="temporary output differs") as error:
        publish_comment_probe(
            source,
            destination,
            _hash(source),
            None,
            options=PublicationOptions(overwrite=overwrite),
        )

    assert error.value.code == "PRESERVATION_CHECK_FAILED"
    if overwrite:
        assert destination.read_bytes() == b"previous output"
    else:
        assert not destination.exists()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


@pytest.fixture
def umask() -> Iterator[Callable[[int], None]]:
    original = os.umask(0o022)

    def apply(value: int) -> None:
        os.umask(value)

    yield apply
    os.umask(original)


@pytest.mark.parametrize("mask", [0o022, 0o077, 0o002])
@pytest.mark.parametrize("overwrite", [False, True])
def test_published_output_mode_follows_umask(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    umask: Callable[[int], None],
    mask: int,
    overwrite: bool,
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    if overwrite:
        destination.write_bytes(b"previous output")
    umask(mask)

    publish_comment_probe(
        source,
        destination,
        _hash(source),
        _content_ref(source),
        options=PublicationOptions(overwrite=overwrite),
    )

    assert stat.S_IMODE(destination.stat().st_mode) == 0o666 & ~mask


@pytest.mark.parametrize("overwrite", [False, True])
def test_publication_syncs_directory_after_final_entry(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overwrite: bool,
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    if overwrite:
        destination.write_bytes(b"previous output")
    original_fsync = os.fsync
    directory_states: list[tuple[bytes, list[Path]]] = []

    def record(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            directory_states.append((destination.read_bytes(), list(tmp_path.glob(".nvert-*.tmp"))))
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record)
    result = publish_comment_probe(
        source, destination, _hash(source), None, options=PublicationOptions(overwrite=overwrite)
    )

    assert directory_states == [(source.read_bytes(), [])]
    assert result.unchanged


@pytest.mark.parametrize(
    ("error_number", "code"),
    [(errno.EINVAL, None), (errno.ENOTSUP, None), (errno.EIO, RejectionCode.OUTPUT_IO)],
)
def test_directory_sync_failure_reporting(
    make_pdf: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
    code: RejectionCode | None,
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    original_fsync = os.fsync

    def fail_directory(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(error_number, os.strerror(error_number))
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_directory)
    if code is None:
        publish_comment_probe(source, destination, _hash(source), None)
    else:
        with pytest.raises(PublicationError, match="directory sync failed") as error:
            publish_comment_probe(source, destination, _hash(source), None)
        assert error.value.code == code
        assert error.value.published_path == destination
        assert "durability is unconfirmed" in str(error.value)
    # The entry is visible before the directory sync; only its durability is unconfirmed.
    assert destination.read_bytes() == source.read_bytes()
    assert not list(tmp_path.glob(".nvert-*.tmp"))


def test_temporary_name_collision_retries(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    occupied = tmp_path / ".nvert-taken.tmp"
    occupied.write_bytes(b"other")
    names = iter(["taken", "free"])
    monkeypatch.setattr(secrets, "token_hex", lambda _: next(names))

    publish_comment_probe(source, destination, _hash(source), None)

    assert destination.read_bytes() == source.read_bytes()
    assert occupied.read_bytes() == b"other"
    assert list(tmp_path.glob(".nvert-*.tmp")) == [occupied]


def test_temporary_name_exhaustion_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    destination = tmp_path / "output.pdf"
    occupied = tmp_path / ".nvert-taken.tmp"
    occupied.write_bytes(b"other")
    monkeypatch.setattr(secrets, "token_hex", lambda _: "taken")

    with pytest.raises(PublicationError, match="temporary output") as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == RejectionCode.OUTPUT_IO
    assert not destination.exists()
    assert occupied.read_bytes() == b"other"


def test_removed_output_directory_during_write_is_rejected(
    make_pdf: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_pdf()
    output_directory = tmp_path / "out"
    output_directory.mkdir()
    moved_directory = tmp_path / "moved"
    destination = output_directory / "output.pdf"
    original_fsync = os.fsync

    def move_directory(descriptor: int) -> None:
        original_fsync(descriptor)
        output_directory.rename(moved_directory)

    monkeypatch.setattr(os, "fsync", move_directory)
    with pytest.raises(PublicationError) as error:
        publish_comment_probe(source, destination, _hash(source), None)

    assert error.value.code == RejectionCode.OUTPUT_CHANGED
    assert not list(moved_directory.iterdir())


@final
class _SnapshotRead(BytesIO):
    """Supply test bytes with the real input descriptor and enforce bounded reads."""

    def __init__(self, stream: BinaryIO, data: bytes) -> None:
        super().__init__(data)
        self._stream = stream

    @override
    def fileno(self) -> int:
        return self._stream.fileno()

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        assert size is not None
        assert 0 < size <= 1024**2
        return super().read(size)

    @override
    def read1(self, size: int | None = -1, /) -> bytes:
        return self.read(size)


def test_publication_bounds_each_snapshot_read(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    data = b"A" * (1024**2) + b"\n"
    source.write_bytes(data)
    with source.open("rb") as original, _SnapshotRead(original, data) as stream:
        initial = os.fstat(stream.fileno())

        assert publish._read_snapshot(stream, initial, len(data)) == data


def test_snapshot_hash_accepts_unchanged_multiblock_input(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    data = b"A" * (1024**2) + b"\n"
    source.write_bytes(data)
    with source.open("rb") as original, _SnapshotRead(original, data) as stream:
        initial = os.fstat(stream.fileno())
        stream.seek(1)

        publish._check_snapshot(source, stream, initial, hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize(
    ("alter", "message"),
    [
        (lambda data: data[:-1], "input size changed"),
        (lambda data: data + b"X", "input size changed"),
        (lambda data: data[:-1] + b"X", "input bytes changed"),
    ],
)
def test_snapshot_rejects_bytes_changed_without_stat_change(
    tmp_path: Path, alter: Callable[[bytes], bytes], message: str
) -> None:
    source = tmp_path / "source.pdf"
    data = b"A" * (1024**2) + b"\n"
    source.write_bytes(data)
    with source.open("rb") as original, _SnapshotRead(original, alter(data)) as stream:
        initial = os.fstat(stream.fileno())

        with pytest.raises(PublicationError, match=message) as error:
            publish._check_snapshot(source, stream, initial, hashlib.sha256(data).hexdigest())
    assert error.value.code == RejectionCode.SOURCE_CHANGED
