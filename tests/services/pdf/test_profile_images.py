import zlib
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf import (
    Invert,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    plan_bytes,
)
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.errors import VerificationError
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.types import ObjectRef
from nvert.services.pdf.verify_images import (
    _check_bilevel_decode,
    _check_image_pixels,
    _check_profile_image,
    _check_unrevised_image,
)
from nvert.services.pdf.verify_transform import verify_transform
from nvert.services.pdf.writer import append_content_batch_revision

_RECOLOR = TransformPolicy(images="recolor")
_INVERT = Invert(canvas="preserve")
_WHITE_POINT = pikepdf.Array([0.9505, 1.0, 1.089])


def _device_image_source(
    samples: bytes, *, bits: int, space: pikepdf.Name, **entries: object
) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(samples)
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 1, 1, bits
    image.ColorSpace = space
    for key, value in entries.items():
        image[f"/{key}"] = value
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def _space(pdf: pikepdf.Pdf, kind: str, icc_profile: Callable[..., bytes]) -> pikepdf.Array:
    if kind == "icc_rgb":
        profile = pdf.make_stream(icc_profile(3), N=3)
        return pikepdf.Array([pikepdf.Name.ICCBased, profile])
    if kind == "icc_gray":
        profile = pdf.make_stream(icc_profile(1), N=1)
        return pikepdf.Array([pikepdf.Name.ICCBased, profile])
    if kind == "calrgb":
        return pikepdf.Array(
            [
                pikepdf.Name.CalRGB,
                pikepdf.Dictionary(WhitePoint=_WHITE_POINT, Gamma=pikepdf.Array([2.2, 2.2, 2.2])),
            ]
        )
    if kind == "lab":
        return pikepdf.Array([pikepdf.Name.Lab, pikepdf.Dictionary(WhitePoint=_WHITE_POINT)])
    return pikepdf.Array(
        [pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=_WHITE_POINT, Gamma=2.2)]
    )


def _profile_image_pdf(
    kind: str, icc_profile: Callable[..., bytes], **entries: object
) -> tuple[bytes, int]:
    channels = 1 if kind in ("icc_gray", "calgray") else 3
    samples = bytes([255] * channels + [40] * channels + [0] * channels + [200] * channels)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"")
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 2, 2, 8
    image.ColorSpace = _space(pdf, kind, icc_profile)
    for key, value in entries.items():
        image[f"/{key}"] = value
    image.write(zlib.compress(samples), filter=pikepdf.Name.FlateDecode)
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"q 50 0 0 50 0 0 cm /Im Do Q")
    output = BytesIO()
    pdf.save(output)
    return output.getvalue(), channels


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )


@pytest.mark.parametrize("channels", [1, 3])
def test_wide_device_images_recolor_without_losing_precision(channels: int) -> None:
    samples = (0, 1, 32768, 65535) * channels
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"".join(value.to_bytes(2, "big") for value in samples))
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 4, 1, 16
    image.ColorSpace = pikepdf.Name.DeviceGray if channels == 1 else pikepdf.Name.DeviceRGB
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        data = updated.pages[0].Resources.XObject.Im.read_bytes()
        assert data == b"".join((65535 - value).to_bytes(2, "big") for value in samples)


def test_cmyk_image_with_explicit_formula_is_marked_approximate() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"\x00\x00\x00\x00")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 1, 1, 8
    image.ColorSpace = pikepdf.Name.DeviceCMYK
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, TransformPolicy(images="recolor", cmyk_conversion="formula"))

    assert not plan.rejected, plan.blockers
    assert plan.approximate
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        converted = updated.pages[0].Resources.XObject.Im
        assert converted.ColorSpace == pikepdf.Name.DeviceRGB
        assert converted.BitsPerComponent == 16


def test_cmyk_image_requires_source_profile() -> None:
    source = _device_image_source(b"\x00\x00\x00\x00", bits=8, space=pikepdf.Name.DeviceCMYK)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert plan.rejected


def test_cmyk_image_uses_supplied_profile(cmyk_profile: bytes) -> None:
    source = _device_image_source(b"\x10\x20\x30\x40", bits=8, space=pikepdf.Name.DeviceCMYK)

    plan = plan_bytes(source, _INVERT, TransformPolicy(images="recolor", cmyk_profile=cmyk_profile))

    assert not plan.rejected, plan.blockers
    assert not plan.approximate
    verify_transform(source, _candidate(source, plan), plan)


def test_cmyk_image_uses_output_intent(cmyk_profile: bytes) -> None:
    source = _device_image_source(b"\x10\x20\x30\x40", bits=8, space=pikepdf.Name.DeviceCMYK)
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.Root.OutputIntents = pikepdf.Array(
            [
                pikepdf.Dictionary(
                    Type=pikepdf.Name.OutputIntent,
                    S=pikepdf.Name.GTS_PDFX,
                    DestOutputProfile=pdf.make_stream(cmyk_profile, N=4),
                )
            ]
        )
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    assert not plan.approximate
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize(
    "entries",
    [
        {"Mask": pikepdf.Array([0, 0])},
        {"Decode": pikepdf.Array([0, 0])},
        {"DecodeParms": pikepdf.Dictionary(Predictor=2)},
        {"Alternates": pikepdf.Array([])},
    ],
)
def test_wide_device_image_rejects_unsafe_formats(entries: dict[str, object]) -> None:
    source = _device_image_source(b"\x00\x01", bits=16, space=pikepdf.Name.DeviceGray, **entries)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


@pytest.mark.parametrize("predictor", [1, 2])
def test_wide_device_image_requires_identity_predictor(predictor: int) -> None:
    samples = b"\x00\x01"
    source = _device_image_source(samples, bits=16, space=pikepdf.Name.DeviceGray)
    with pikepdf.open(BytesIO(source)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        image.write(zlib.compress(samples), filter=pikepdf.Name.FlateDecode)
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=1, Colors=1, BitsPerComponent=16
        )
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    if predictor == 1:
        assert not plan.rejected, plan.blockers
        verify_transform(source, _candidate(source, plan), plan)
    else:
        assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}
        with pikepdf.open(BytesIO(source)) as pdf:
            ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
        decoder = IndependentContentDecoder(source, inspect_bytes(source))
        with pytest.raises(VerificationError, match="predictor"):
            _check_image_pixels((decoder, decoder), ref, _INVERT)


def test_wide_device_image_rejects_truncated_samples() -> None:
    source = _device_image_source(b"\x00", bits=16, space=pikepdf.Name.DeviceGray)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_wide_image_verifier_rejects_zero_width() -> None:
    source = _device_image_source(b"\x00\x01", bits=16, space=pikepdf.Name.DeviceGray)
    with pikepdf.open(BytesIO(source)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        image.Width = 0
        ref = ObjectRef(*image.objgen)
        output = BytesIO()
        pdf.save(output)
    invalid = output.getvalue()
    decoder = IndependentContentDecoder(invalid, inspect_bytes(invalid))

    with pytest.raises(VerificationError, match="dimensions"):
        _check_image_pixels((decoder, decoder), ref, _INVERT)


@pytest.mark.parametrize(
    "decode",
    [pikepdf.Array([0, 100]), pikepdf.Array([0, 100, -80, 80, "bad", 60])],
)
def test_lab_image_rejects_invalid_decode(
    icc_profile: Callable[..., bytes], decode: pikepdf.Array
) -> None:
    source, _ = _profile_image_pdf("lab", icc_profile, Decode=decode)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_verifier_rejects_forged_wide_device_pixel() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"\x00\x01")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 1, 1, 16
    image.ColorSpace = pikepdf.Name.DeviceGray
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    forged = replace(revision, decoded=b"\x00\x01")
    wrong = replace(plan, object_revisions=(forged,))

    with pytest.raises(VerificationError, match="16-bit image samples differ"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_lab_image_with_explicit_decode_is_verified(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf(
        "lab", icc_profile, Decode=pikepdf.Array([0, 100, -80, 80, -60, 60])
    )

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        image = updated.pages[0].Resources.XObject.Im
        assert "/Decode" not in image
        assert image.ColorSpace == pikepdf.Name.DeviceRGB


def test_lab_verifier_requires_decode_removal(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf(
        "lab", icc_profile, Decode=pikepdf.Array([0, 100, -80, 80, -60, 60])
    )
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    wrong_revision = replace(
        revision, entries=tuple(entry for entry in revision.entries if entry[0] != "/Decode")
    )
    wrong = replace(plan, object_revisions=(wrong_revision,))

    with pytest.raises(VerificationError, match="16-bit device image"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_wide_device_image_honors_reversed_decode() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"\x00\x01\xff\xff")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 2, 1, 16
    image.ColorSpace = pikepdf.Name.DeviceGray
    image.Decode = pikepdf.Array([1, 0])
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert updated.pages[0].Resources.XObject.Im.read_bytes() == b"\xff\xfe\x00\x00"


def test_wide_gray_image_rejects_chromatic_target() -> None:
    source = _device_image_source(b"\x20\x00", bits=16, space=pikepdf.Name.DeviceGray)

    plan = plan_bytes(source, SetColor((255, 0, 0)), _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


@pytest.mark.parametrize(
    ("candidate_samples", "entries", "operation", "message"),
    [
        (b"\x00\x01", {"Mask": pikepdf.Array([0, 0])}, _INVERT, "format"),
        (b"\x00", {}, _INVERT, "sample count"),
        (b"\x00\x01", {}, SetColor((255, 0, 0)), "color family"),
    ],
)
def test_wide_image_verifier_rejects_unsafe_source_or_output(
    candidate_samples: bytes, entries: dict[str, object], operation: Invert | SetColor, message: str
) -> None:
    source = _device_image_source(b"\x00\x01", bits=16, space=pikepdf.Name.DeviceGray, **entries)
    candidate = _device_image_source(
        candidate_samples, bits=16, space=pikepdf.Name.DeviceGray, **entries
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(candidate, inspect_bytes(candidate)),
    )

    with pytest.raises(VerificationError, match=message):
        _check_image_pixels(decoders, ref, operation)


@pytest.mark.parametrize("kind", ["icc_rgb", "icc_gray", "calrgb", "calgray", "lab"])
def test_cie_images_become_verified_wide_screen_images(
    icc_profile: Callable[..., bytes], kind: str
) -> None:
    source, channels = _profile_image_pdf(kind, icc_profile)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        family = pikepdf.Name.DeviceGray if channels == 1 else pikepdf.Name.DeviceRGB
        assert image.ColorSpace == family
        assert image.BitsPerComponent == 16
        data = image.read_bytes()
    assert len(data) == 2 * 4 * channels
    # The black sample becomes white; its components stay inside the screen tolerance.
    black = data[4 * channels : 6 * channels]
    if kind != "lab":
        assert all(
            int.from_bytes(black[offset : offset + 2], "big") >= 65_535 - 66
            for offset in range(0, len(black), 2)
        )


def test_verifier_rejects_a_forged_wide_sample(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    assert revision.decoded is not None
    forged = bytes([revision.decoded[0] ^ 0x40]) + revision.decoded[1:]
    wrong = replace(plan, object_revisions=(replace(revision, decoded=forged),))

    with pytest.raises(VerificationError, match="pixel 0 differs"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_verifier_rejects_a_narrow_rewrite(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    narrow = replace(revision, entries=(("/ColorSpace", b"/DeviceRGB"),))
    wrong = replace(plan, object_revisions=(narrow,))

    with pytest.raises(VerificationError, match="16-bit device image"):
        verify_transform(source, _candidate(source, wrong), wrong)


@pytest.mark.parametrize(
    "entries",
    [
        {"Decode": pikepdf.Array([1, 0, 1, 0, 1, 0])},
        {"Mask": pikepdf.Array([0, 10, 0, 10, 0, 10])},
    ],
)
def test_cie_images_with_decode_or_color_keys_are_blocked(
    icc_profile: Callable[..., bytes], entries: dict[str, object]
) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile, **entries)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_skipped_cie_images_are_unchanged(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)

    plan = plan_bytes(source, _INVERT)

    assert not plan.rejected, plan.blockers
    assert not plan.object_revisions


def _replace_space(source: bytes, space: object) -> bytes:
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.ColorSpace = space
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "space",
    [
        pikepdf.Array([pikepdf.Name.Separation, pikepdf.Name.Spot, pikepdf.Name.DeviceRGB]),
    ],
)
def test_other_cie_and_special_image_spaces_stay_blocked(
    icc_profile: Callable[..., bytes], space: pikepdf.Array
) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)

    plan = plan_bytes(_replace_space(source, space), _INVERT, _RECOLOR)

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_profile_images_with_too_many_colors_are_blocked(
    icc_profile: Callable[..., bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("nvert.services.pdf.images._MAX_PROFILE_COLORS", 2)
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert any("too many distinct colors" in item.message for item in plan.blockers)


def test_profile_images_with_an_invalid_profile_are_blocked(
    icc_profile: Callable[..., bytes],
) -> None:
    source, _ = _profile_image_pdf("icc_rgb", lambda _channels: b"not a profile")

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert any("cannot be converted" in item.message for item in plan.blockers)


def test_gray_profile_images_cannot_take_a_color_target(
    icc_profile: Callable[..., bytes],
) -> None:
    source, _ = _profile_image_pdf("icc_gray", icc_profile)

    plan = plan_bytes(source, SetColor((255, 0, 0)), _RECOLOR)

    assert any("cannot be represented" in item.message for item in plan.blockers)


def test_profile_verifier_rejects_short_data_and_foreign_targets(
    icc_profile: Callable[..., bytes],
) -> None:
    source, _ = _profile_image_pdf("icc_gray", icc_profile)
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    assert revision.decoded is not None
    short = replace(plan, object_revisions=(replace(revision, decoded=revision.decoded[:-2]),))
    with pytest.raises(VerificationError, match="sample count differs"):
        verify_transform(source, _candidate(source, short), short)

    candidate = _candidate(source, plan)
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(candidate, inspect_bytes(candidate)),
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    with pytest.raises(VerificationError, match="leaves its family"):
        _check_profile_image(decoders, ref, SetColor((255, 0, 0)))
    assert not _check_profile_image((decoders[0], decoders[0]), ObjectRef(1, 0), _INVERT)


def test_profile_images_keep_their_soft_mask(icc_profile: Callable[..., bytes]) -> None:
    source, _ = _profile_image_pdf("icc_rgb", icc_profile)
    with pikepdf.open(BytesIO(source)) as pdf:
        mask = pdf.make_stream(b"")
        mask.write(zlib.compress(b"\xff" * 4), filter=pikepdf.Name.FlateDecode)
        mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        mask.Width, mask.Height, mask.BitsPerComponent = 2, 2, 8
        mask.ColorSpace = pikepdf.Name.DeviceGray
        pdf.pages[0].Resources.XObject.Im.SMask = mask
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def _rgb_image(pdf: pikepdf.Pdf, samples: bytes = b"\x10\x20\x30") -> pikepdf.Stream:
    image = pdf.make_stream(b"")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 1, 1, 8
    image.ColorSpace = pikepdf.Name.DeviceRGB
    image.write(zlib.compress(samples), filter=pikepdf.Name.FlateDecode)
    return image


def _appearance_pdf(*, pages: int) -> bytes:
    pdf = pikepdf.new()
    image = _rgb_image(pdf)
    appearance = pdf.make_stream(
        b"q 10 0 0 10 0 0 cm /Im Do Q",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
    )
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(100, 100))
        page.obj.Contents = pdf.make_stream(b"0.2 g 0 0 5 5 re f")
        annotation = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=pikepdf.Array([0, 0, 10, 10]),
            AP=pikepdf.Dictionary(N=appearance),
        )
        page.obj.Annots = pikepdf.Array([pdf.make_indirect(annotation)])
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_images_in_owned_appearances_are_recolored() -> None:
    source = _appearance_pdf(pages=1)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        appearance = pdf.pages[0].Annots[0].AP.N
        assert appearance.Resources.XObject.Im.read_bytes() == b"\xef\xdf\xcf"


def test_images_in_appearances_of_unselected_pages_are_blocked() -> None:
    source = _appearance_pdf(pages=2)

    plan = plan_bytes(source, _INVERT, TransformPolicy(images="recolor", pages=(0,)))

    assert any("shared or protected" in item.message for item in plan.blockers)


def _soft_mask_pdf(*, image_in_mask: bool) -> bytes:
    pdf = pikepdf.new()
    image = _rgb_image(pdf)
    group = pdf.make_stream(
        b"q 10 0 0 10 0 0 cm /Im Do Q" if image_in_mask else b"1 g 0 0 10 10 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 10, 10]),
        Group=pikepdf.Dictionary(S=pikepdf.Name.Transparency, CS=pikepdf.Name.DeviceGray),
        Resources=pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Im=image) if image_in_mask else pikepdf.Dictionary()
        ),
    )
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Im=image),
        ExtGState=pikepdf.Dictionary(
            Gs=pikepdf.Dictionary(SMask=pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group))
        ),
    )
    content = b"q /Gs gs 0.2 g 0 0 5 5 re f Q"
    if not image_in_mask:
        content += b" q 10 0 0 10 20 20 cm /Im Do Q"
    page.obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def test_a_soft_mask_elsewhere_on_the_page_does_not_block_an_image() -> None:
    source = _soft_mask_pdf(image_in_mask=False)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    assert len(plan.object_revisions) == 1
    verify_transform(source, _candidate(source, plan), plan)


def test_images_that_define_a_soft_mask_are_never_recolored() -> None:
    source = _soft_mask_pdf(image_in_mask=True)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.object_revisions


def _bilevel_pdf(filter_name: str, **entries: object) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"\x26\xa0\x08\x00\x80\x08\x00\x80")
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 8, 1, 1
    image.ColorSpace = pikepdf.Name.DeviceGray
    image.Filter = pikepdf.Name(filter_name)
    if filter_name == "/CCITTFaxDecode":
        image.DecodeParms = pikepdf.Dictionary(K=-1, Columns=8)
    for key, value in entries.items():
        image[f"/{key}"] = value
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"q 50 0 0 50 0 0 cm /Im Do Q")
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize("filter_name", ["/CCITTFaxDecode", "/JBIG2Decode"])
@pytest.mark.parametrize("filter_array", [False, True])
@pytest.mark.parametrize(("decode", "flipped"), [(None, [1, 0]), ([1, 0], [0, 1])])
def test_bilevel_images_invert_through_decode_only(
    filter_name: str, filter_array: bool, decode: list[int] | None, flipped: list[int]
) -> None:
    entries = {} if decode is None else {"Decode": pikepdf.Array(decode)}
    if filter_array:
        entries["Filter"] = pikepdf.Array([pikepdf.Name(filter_name)])
    source = _bilevel_pdf(filter_name, **entries)

    plan = plan_bytes(source, _INVERT, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert [int(item) for item in updated.Decode] == flipped
        assert updated.read_raw_bytes() == original.read_raw_bytes()


@pytest.mark.parametrize("filter_name", ["/CCITTFaxDecode", "/JBIG2Decode"])
@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (SetColor((128, 128, 128)), [128 / 255, 128 / 255]),
        (Replace((0, 0, 0), (128, 128, 128)), [128 / 255, 1]),
        (Replace((255, 255, 255), (0, 0, 0)), [0, 0]),
    ],
)
def test_bilevel_images_recolor_through_decode_only(
    filter_name: str, operation: SetColor | Replace, expected: list[float]
) -> None:
    source = _bilevel_pdf(filter_name)
    plan = plan_bytes(source, operation, _RECOLOR)

    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert [float(item) for item in updated.Decode] == pytest.approx(expected, abs=0.000001)
        assert updated.read_raw_bytes() == original.read_raw_bytes()


def test_bilevel_unmatched_replace_keeps_image_unchanged() -> None:
    source = _bilevel_pdf("/CCITTFaxDecode")
    plan = plan_bytes(source, Replace((128, 128, 128), (0, 0, 0)), _RECOLOR)

    assert not plan.rejected, plan.blockers
    assert not plan.object_revisions
    verify_transform(source, source, plan)


def test_bilevel_images_reject_non_gray_targets_and_masks() -> None:
    assert any(
        "cannot be represented as gray" in item.message
        for item in plan_bytes(
            _bilevel_pdf("/JBIG2Decode"), SetColor((255, 0, 0)), _RECOLOR
        ).blockers
    )
    masked = _bilevel_pdf("/JBIG2Decode", Mask=pikepdf.Array([0, 0]))
    assert any(
        "not qualified" in item.message for item in plan_bytes(masked, _INVERT, _RECOLOR).blockers
    )
    skewed = _bilevel_pdf("/JBIG2Decode", Decode=pikepdf.Array([0, 0.5]))
    assert any(
        "Decode mapping" in item.message for item in plan_bytes(skewed, _INVERT, _RECOLOR).blockers
    )


def test_bilevel_verifier_rejects_an_unflipped_decode() -> None:
    source = _bilevel_pdf("/JBIG2Decode")
    plan = plan_bytes(source, _INVERT, _RECOLOR)
    (revision,) = plan.object_revisions
    wrong = replace(plan, object_revisions=(replace(revision, entries=(("/Decode", b"[0 1]"),)),))

    with pytest.raises(VerificationError, match="differs from operation"):
        verify_transform(source, _candidate(source, wrong), wrong)


@pytest.mark.parametrize("entry", ["Alternates", "OPI"])
def test_bilevel_verifier_rejects_unqualified_source_metadata(entry: str) -> None:
    source = _bilevel_pdf("/JBIG2Decode", **{entry: pikepdf.Dictionary()})
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    with pytest.raises(VerificationError, match="revision is unqualified"):
        _check_bilevel_decode((decoder, decoder), ref, _INVERT)


def test_bilevel_verifier_rejects_unqualified_unrevised_image() -> None:
    source = _bilevel_pdf("/JBIG2Decode", Mask=pikepdf.Array([0, 0]))
    decoder = IndependentContentDecoder(source, inspect_bytes(source))
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)

    with pytest.raises(VerificationError, match="revision is unqualified"):
        _check_unrevised_image(decoder, ref, Replace((128, 128, 128), (0, 0, 0)))
