import zlib
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import Invert, RejectionCode, SetColor, TransformPolicy, plan_bytes
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.verify_transform import verify_transform
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _image(pdf: pikepdf.Pdf, samples: bytes, *, gray: bool = False) -> pikepdf.Stream:
    stream = pdf.make_stream(b"")
    stream.Type = pikepdf.Name.XObject
    stream.Subtype = pikepdf.Name.Image
    stream.Width = 1
    stream.Height = 1
    stream.BitsPerComponent = 8
    stream.ColorSpace = pikepdf.Name.DeviceGray if gray else pikepdf.Name.DeviceRGB
    stream.write(zlib.compress(samples), filter=pikepdf.Name.FlateDecode)
    return stream


def test_skip_keeps_image_bytes_and_recolor_inverts_samples(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x0a\x14\x1e")))

    source = content_pdf(b"/Im Do", resources=resources)
    skipped = plan_bytes(source, Invert(canvas="preserve"))
    assert skipped.unchanged
    assert skipped.counts.images_skipped == 1

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    assert plan.counts.images_recolored == 1
    assert plan.counts.images_skipped == 0
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xf5\xeb\xe1"


def test_shared_image_is_recolored_once_for_both_pages(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x00", gray=True)))

    source = content_pdf(pages=((b"/Im Do",), (b"/Im Do",)), resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    assert plan.counts.images_recolored == 1
    assert plan.affected_pages == (0, 1)


def test_recolor_rejects_masked_image(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00")
        image.Mask = pikepdf.Array([0, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_recolor_rejects_image_used_as_another_images_mask(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x00", gray=True)
        parent = _image(pdf, b"\x00\x00\x00")
        parent.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=mask, Parent=parent))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    assert "protected or shared" in plan.blockers[0].message


def test_recolor_rejects_unqualified_codec_and_non_gray_target(content_pdf: Build) -> None:
    def compressed(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00")
        image.write(b"not a jpeg", filter=pikepdf.Name.DCTDecode)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=compressed)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]

    def gray(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x00", gray=True)))

    source = content_pdf(b"/Im Do", resources=gray)
    plan = plan_bytes(source, SetColor((255, 0, 0)), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_image_policy_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError, match="image policy"):
        TransformPolicy(images="pixels")  # type: ignore[arg-type] - invalid input is under test


def test_contract_rejects_wrong_image_pixels(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x0a", gray=True)))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    wrong = replace(
        plan,
        object_revisions=(replace(plan.object_revisions[0], decoded=b"\x00"),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="image pixels"):
        verify_transform(source, candidate, wrong)
