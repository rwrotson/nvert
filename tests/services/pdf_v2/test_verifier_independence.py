from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import (
    Invert,
    SetColor,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2 import images as planner_images
from nvert.services.pdf_v2 import inline_images as planner_inline
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.inline_syntax import InlineImage, scan_inline_images
from nvert.services.pdf_v2.lzw import INLINE_MAX_CLEAR_CODES
from nvert.services.pdf_v2.pixels import color_key_preserved, map_packed, unpack_codes
from nvert.services.pdf_v2.verify_images import _expected_sample
from nvert.services.pdf_v2.verify_inline import _check_inline_pair
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]

_RECOLOR = TransformPolicy(images="recolor")


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


def _off_by_one(original: Callable[..., bytes]) -> Callable[..., bytes]:
    def recolor(*args: object, **kwargs: object) -> bytes:
        return bytes(value ^ 1 for value in original(*args, **kwargs))

    return recolor


def _image_page() -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(
        b"x",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        BitsPerComponent=8,
        ColorSpace=pikepdf.Name.DeviceGray,
    )
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def _appearance_page(content_pdf: Build, appearance: bytes) -> bytes:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0.2 g 0 0 1 1 re f")))
    form = pdf.make_stream(
        appearance,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 1, 1]),
    )
    annotation = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Link,
        Rect=pikepdf.Array([0, 0, 1, 1]),
        AP=pikepdf.Dictionary(N=form),
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_verifier_rejects_wrong_planner_image_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        planner_images, "recolor_samples", _off_by_one(planner_images.recolor_samples)
    )
    source = _image_page()
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers

    with pytest.raises(VerificationError, match="revised image pixels differ"):
        verify_transform(source, _candidate(source, plan), plan)


def test_verifier_rejects_wrong_planner_inline_samples(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    # inline_images binds the image planner's function under the same name.
    monkeypatch.setattr(
        planner_inline, "recolor_samples", _off_by_one(planner_images.recolor_samples)
    )
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), _RECOLOR)
    assert not plan.rejected, plan.blockers

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, _candidate(source, plan), plan)


def test_verifier_rejects_a_wrong_appearance_color(content_pdf: Build) -> None:
    source = _appearance_page(content_pdf, b"0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    revision = next(item for item in plan.object_revisions if item.decoded is not None)
    assert revision.decoded == b"0.8 g 0 0 1 1 re f"
    forged = replace(
        plan,
        object_revisions=tuple(
            replace(item, decoded=b"0.7 g 0 0 1 1 re f") if item is revision else item
            for item in plan.object_revisions
        ),
    )

    with pytest.raises(VerificationError, match="appearance color differs"):
        verify_transform(source, _candidate(source, forged), forged)


@pytest.mark.parametrize(
    "decoded", [b"0.8 g 0 0 1 2 re f", b"0.8 g 0 0 1 1 re f 0.8 g 0 0 1 1 re f", b"0.8 g"]
)
def test_verifier_rejects_a_changed_appearance_program(content_pdf: Build, decoded: bytes) -> None:
    source = _appearance_page(content_pdf, b"0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, Invert(canvas="preserve"))
    forged = replace(
        plan,
        object_revisions=tuple(
            replace(item, decoded=decoded) if item.decoded is not None else item
            for item in plan.object_revisions
        ),
    )

    with pytest.raises(VerificationError, match="appearance color differs"):
        verify_transform(source, _candidate(source, forged), forged)


def test_appearance_already_at_the_planned_target_needs_no_revision(content_pdf: Build) -> None:
    # 128/255 is 0.50196..., which the plan writes and compares with six places.
    source = _appearance_page(content_pdf, b"0.501961 g 0 0 1 1 re f")
    plan = plan_bytes(source, SetColor((128, 128, 128)))
    assert not plan.rejected, plan.blockers
    assert all(item.decoded is None for item in plan.object_revisions)

    verify_transform(source, _candidate(source, plan), plan)


def _gray(data: bytes) -> InlineImage:
    return InlineImage(0, data, b"", b"", "DeviceGray", 1, 8, len(data), 1, (), len(data))


def test_verifier_rejects_inline_data_with_a_new_end_word(content_pdf: Build) -> None:
    plan = plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), Invert(canvas="preserve"), _RECOLOR)
    before = _gray(bytes(255 - value for value in b" EI "))

    with pytest.raises(VerificationError, match="EI word"):
        _check_inline_pair(before, _gray(b" EI "), plan, INLINE_MAX_CLEAR_CODES, selected=True)


def test_verifier_rejects_undecodable_inline_data(content_pdf: Build) -> None:
    plan = plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), Invert(canvas="preserve"), _RECOLOR)
    image = replace(_gray(b"zz>"), filters=("/AHx",), samples=1, width=1)

    with pytest.raises(VerificationError, match="inline image data is unsupported"):
        _check_inline_pair(image, image, plan, INLINE_MAX_CLEAR_CODES, selected=True)


def test_verifier_checks_reversed_inline_decode_independently(content_pdf: Build) -> None:
    plan = plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), SetColor((0, 0, 0)), _RECOLOR)
    before = replace(_gray(b"x"), decode_present=True, decode_reversals=(True,))
    after = replace(before, data=b"\xff")

    _check_inline_pair(before, after, plan, INLINE_MAX_CLEAR_CODES, selected=True)

    with pytest.raises(VerificationError, match="parameters changed"):
        _check_inline_pair(
            before,
            replace(after, decode_reversals=(False,)),
            plan,
            INLINE_MAX_CLEAR_CODES,
            selected=True,
        )
    with pytest.raises(VerificationError, match="pixels differ"):
        _check_inline_pair(
            before, replace(after, data=b"\x00"), plan, INLINE_MAX_CLEAR_CODES, selected=True
        )
    unsupported = replace(before, decode_reversals=None)
    with pytest.raises(VerificationError, match="Decode recoloring is unsupported"):
        _check_inline_pair(unsupported, unsupported, plan, INLINE_MAX_CLEAR_CODES, selected=True)
    with pytest.raises(VerificationError, match="pixels differ"):
        _check_inline_pair(before, after, plan, INLINE_MAX_CLEAR_CODES, selected=False)


@pytest.mark.parametrize(
    ("image", "message"),
    [
        (replace(_gray(b"x"), family="Indexed"), "color space recoloring"),
        (replace(_gray(b"x"), filters=("/DCT",)), "JPEG recoloring"),
    ],
)
def test_verifier_rejects_unqualified_inline_recolor_format(
    content_pdf: Build, image: InlineImage, message: str
) -> None:
    plan = plan_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"), Invert(canvas="preserve"), _RECOLOR)

    with pytest.raises(VerificationError, match=message):
        _check_inline_pair(image, image, plan, INLINE_MAX_CLEAR_CODES, selected=True)


def test_gray_sample_cannot_take_a_chromatic_target() -> None:
    with pytest.raises(VerificationError, match="another family"):
        _expected_sample((10,), "DeviceGray", SetColor((255, 0, 0)))


@pytest.mark.parametrize(
    "parameters",
    [
        b"/W 1 /Width 1 /H 1 /CS /G /BPC 8",
        b"/W 1 /H 1 /Height 1 /CS /G /BPC 8",
        b"/W 1 /H 1 /CS /G /ColorSpace /G /BPC 8",
        b"/W 1 /H 1 /CS /G /BPC 8 /BitsPerComponent 8",
    ],
)
def test_inline_parser_rejects_both_spellings_of_a_key(parameters: bytes) -> None:
    with pytest.raises(ValueError, match="parameters are unsupported"):
        scan_inline_images(b"BI " + parameters + b" ID x EI")


def test_packed_samples_keep_row_padding() -> None:
    # Two rows of three 2-bit samples; the low two bits of each row are padding.
    data = bytes((0b00011011, 0b11100110))

    assert unpack_codes(data, 2, 3) == [0, 1, 2, 3, 2, 1]
    assert map_packed(data, 2, 3, lambda code: 3 - code) == bytes((0b11100111, 0b00011010))


def test_color_key_state_must_not_change() -> None:
    ranges = ((0, 9),)

    assert color_key_preserved(b"\x05\x20", b"\x00\x30", 1, ranges)
    assert not color_key_preserved(b"\x05\x20", b"\x20\x05", 1, ranges)
