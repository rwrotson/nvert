import base64
import hashlib
import zlib
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from typing import Any, cast

import pikepdf
import pytest
from PIL import Image
from pypdf import PdfReader
from pypdf._codecs._codecs import LzwCodec
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject

import nvert.services.pdf.images as image_module
from nvert.services.pdf import (
    Background,
    ImagePolicy,
    Invert,
    RejectionCode,
    Replace,
    SetColor,
    TransformPolicy,
    plan_bytes,
)
from nvert.services.pdf.decode import IndependentContentDecoder, decode_stream_bytes
from nvert.services.pdf.errors import InspectionError, VerificationError
from nvert.services.pdf.images import _rgb_dct_parameters, _rgb_dct_revision
from nvert.services.pdf.inline_images import _encode_samples
from nvert.services.pdf.inline_syntax import decode_inline_samples, scan_inline_images
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.lzw import encode_lzw
from nvert.services.pdf.types import InspectionPolicy, ObjectRef, ObjectRevision
from nvert.services.pdf.verify_images import (
    _check_image_color_key,
    _check_image_mask_pixels,
    _check_image_pixels,
    _check_packed_image_color_key,
    _check_rgb_dct_decode,
    _check_rgb_dct_parameters,
    _check_unrevised_image,
    _image_color_key,
    _image_explicit_mask,
    _image_format,
    _image_soft_mask,
    _ImageExpectation,
    check_image_revisions,
    expected_packed_bytes,
)
from nvert.services.pdf.verify_transform import _raw_color_ops, verify_transform
from nvert.services.pdf.writer import append_content_batch_revision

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


def _packed_image(
    pdf: pikepdf.Pdf, samples: bytes, bits: int, width: int, height: int = 1
) -> pikepdf.Stream:
    image = _image(pdf, samples, gray=True)
    image.BitsPerComponent = bits
    image.Width = width
    image.Height = height
    return image


def _unfiltered_image_pdf(
    bits: int,
    space: pikepdf.Name,
    size: tuple[int, int],
    samples: bytes,
    *,
    decoder_parameters: bool = False,
) -> bytes:
    width, height = size
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(samples)
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = width
    image.Height = height
    image.BitsPerComponent = bits
    image.ColorSpace = space
    if decoder_parameters:
        image.DecodeParms = pikepdf.Dictionary(Predictor=1)
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def _gray_jpeg_pdf(samples: bytes, *, parameters: pikepdf.Dictionary | None = None) -> bytes:
    encoded = BytesIO()
    Image.frombytes("L", (2, 2), samples).save(encoded, format="JPEG", quality=100)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(encoded.getvalue())
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 2
    image.BitsPerComponent = 8
    image.ColorSpace = pikepdf.Name.DeviceGray
    image.Filter = pikepdf.Name.DCTDecode
    if parameters is not None:
        image.DecodeParms = parameters
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def _rgb_jpeg_pdf(
    samples: bytes, *, parameters: pikepdf.Dictionary | pikepdf.Array | None = None
) -> bytes:
    encoded = BytesIO()
    Image.frombytes("RGB", (2, 2), samples).save(encoded, format="JPEG", quality=100)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(encoded.getvalue())
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 2
    image.BitsPerComponent = 8
    image.ColorSpace = pikepdf.Name.DeviceRGB
    image.Filter = pikepdf.Name.DCTDecode
    if parameters is not None:
        image.DecodeParms = parameters
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    return output.getvalue()


def _wrapped_jpeg_pdf(source: bytes, outer: str, parameters: pikepdf.Object | None) -> bytes:
    with pikepdf.open(BytesIO(source)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        image.write(
            _encode(image.read_raw_bytes(), (outer,)),
            filter=pikepdf.Array([pikepdf.Name("/" + outer), pikepdf.Name.DCTDecode]),
        )
        if parameters is not None:
            image.DecodeParms = parameters
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


def _wrapped_rgb_jpeg_pdf(outer: str, parameters: pikepdf.Object | None = None) -> bytes:
    source = _rgb_jpeg_pdf(bytes((0, 40, 80, 120, 160, 200, 255, 30, 60, 90, 130, 170)))
    return _wrapped_jpeg_pdf(source, outer, parameters)


@pytest.mark.parametrize(
    ("bits", "space", "size", "samples", "expected"),
    [
        (8, pikepdf.Name.DeviceGray, (1, 1), b"x", b"\x87"),
        (8, pikepdf.Name.DeviceRGB, (1, 1), b"xyz", b"\x87\x86\x85"),
        (2, pikepdf.Name.DeviceGray, (3, 2), b"\x1b\xe4", b"\xe7\x18"),
    ],
)
def test_unfiltered_image_recolors(
    bits: int,
    space: pikepdf.Name,
    size: tuple[int, int],
    samples: bytes,
    expected: bytes,
) -> None:
    source = _unfiltered_image_pdf(bits, space, size, samples)
    with pikepdf.open(BytesIO(source)) as pdf:
        assert "/Filter" not in pdf.pages[0].Resources.XObject.Im
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert image.Width == size[0]
        assert image.Height == size[1]


@pytest.mark.parametrize("gray", [False, True])
def test_invert_updates_color_key_range_without_changing_coverage(
    content_pdf: Build, gray: bool
) -> None:
    channels = 1 if gray else 3
    samples = bytes([0] * channels + [255] * channels)

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, samples, gray=gray)
        image.Width = 2
        image.Mask = pikepdf.Array([0, 0] * channels)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == bytes(255 - value for value in samples)
        assert list(image.Mask) == [255, 255] * channels
        ref = ObjectRef(*image.objgen)
        image.Mask = pikepdf.Array([0, 0] * channels)
        output = BytesIO()
        pdf.save(output)
    wrong = output.getvalue()
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(wrong, inspect_bytes(wrong)),
    )
    with pytest.raises(VerificationError, match="color key transparency differs"):
        _check_image_pixels(decoders, ref, Invert(canvas="preserve"))


@pytest.mark.parametrize(
    ("source_mask", "candidate_mask", "after"),
    [
        (None, [0, 0], b"\x00\xff"),
        ([0, 0], [255, 255], b"\x00\xff"),
        ([0, 0], [255, 255], b"\x01\x00"),
    ],
)
def test_image_verifier_rejects_color_key_mask_or_coverage_mutation(
    content_pdf: Build, source_mask: list[int] | None, candidate_mask: list[int], after: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00\xff", gray=True)
        image.Width = 2
        if source_mask is not None:
            image.Mask = pikepdf.Array(source_mask)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    readers = (PdfReader(BytesIO(source)), PdfReader(BytesIO(source)))
    streams: list[StreamObject] = []
    for reader in readers:
        resources_value = reader.pages[0]["/Resources"]
        assert isinstance(resources_value, DictionaryObject)
        xobjects = resources_value["/XObject"]
        assert isinstance(xobjects, DictionaryObject)
        stream = xobjects["/Im"]
        assert isinstance(stream, StreamObject)
        streams.append(stream)
    streams[1][NameObject("/Mask")] = ArrayObject(NumberObject(item) for item in candidate_mask)
    expectation = _ImageExpectation(streams[0], b"\x00\xff", after, 1, None)

    with pytest.raises(VerificationError, match="color key"):
        _check_image_color_key(expectation, streams[1], after, Invert(canvas="preserve"))


@pytest.mark.parametrize(
    "parameters", [None, pikepdf.Dictionary(), pikepdf.Dictionary(ColorTransform=0)]
)
def test_grayscale_jpeg_image_recolors_losslessly(parameters: pikepdf.Dictionary | None) -> None:
    samples = bytes((0, 64, 128, 255))
    source = _gray_jpeg_pdf(samples, parameters=parameters)
    with pikepdf.open(BytesIO(source)) as pdf:
        raw = pdf.pages[0].Resources.XObject.Im.read_raw_bytes()
    with Image.open(BytesIO(raw)) as jpeg:
        decoded = jpeg.tobytes()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.Filter == pikepdf.Name.FlateDecode
        assert image.read_bytes() == bytes(255 - value for value in decoded)


@pytest.mark.parametrize("outer", ["ASCII85Decode", "ASCIIHexDecode", "RunLengthDecode"])
@pytest.mark.parametrize("parameters", [False, True])
def test_grayscale_jpeg_wrapped_filter_recolors_without_jpeg_recompression(
    outer: str, parameters: bool
) -> None:
    raw = _gray_jpeg_pdf(bytes((0, 64, 128, 255)))
    decoder_parameters = (
        pikepdf.Array([None, pikepdf.Dictionary(ColorTransform=0)]) if parameters else None
    )
    source = _wrapped_jpeg_pdf(raw, outer, decoder_parameters)
    with pikepdf.open(BytesIO(raw)) as pdf:
        jpeg_data = pdf.pages[0].Resources.XObject.Im.read_raw_bytes()
    with Image.open(BytesIO(jpeg_data)) as jpeg:
        decoded = jpeg.tobytes()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.Filter == pikepdf.Name.FlateDecode
        assert image.read_bytes() == bytes(255 - value for value in decoded)


@pytest.mark.parametrize(
    "parameters",
    [
        None,
        pikepdf.Dictionary(),
        pikepdf.Array([pikepdf.Dictionary()]),
        pikepdf.Dictionary(ColorTransform=0),
        pikepdf.Dictionary(ColorTransform=1),
        pikepdf.Array([pikepdf.Dictionary(ColorTransform=1)]),
        pikepdf.Array([None]),
    ],
)
def test_rgb_jpeg_inverts_by_decode_without_changing_jpeg(
    parameters: pikepdf.Dictionary | pikepdf.Array | None,
) -> None:
    source = _rgb_jpeg_pdf(
        bytes((0, 40, 80, 120, 160, 200, 255, 30, 60, 90, 130, 170)), parameters=parameters
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert list(updated.Decode) == [1, 0, 1, 0, 1, 0]


@pytest.mark.parametrize("outer", ["ASCII85Decode", "ASCIIHexDecode", "RunLengthDecode"])
@pytest.mark.parametrize("parameters", [False, True])
def test_rgb_jpeg_wrapped_ascii_filter_preserves_encoded_bytes(
    outer: str, parameters: bool
) -> None:
    decoder_parameters = (
        pikepdf.Array([None, pikepdf.Dictionary(ColorTransform=1)]) if parameters else None
    )
    source = _wrapped_rgb_jpeg_pdf(outer, decoder_parameters)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert list(updated.Decode) == [1, 0, 1, 0, 1, 0]


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(ColorTransform=1),
        pikepdf.Array([None]),
        pikepdf.Array([pikepdf.Dictionary(Predictor=1), None]),
        pikepdf.Array([None, pikepdf.Dictionary(ColorTransform=2)]),
    ],
)
def test_rgb_jpeg_wrapped_filter_rejects_invalid_parameters(parameters: pikepdf.Object) -> None:
    source = _wrapped_rgb_jpeg_pdf("ASCIIHexDecode", parameters)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert plan.rejected
    assert {blocker.code for blocker in plan.blockers} <= {
        RejectionCode.UNSUPPORTED_FILTER,
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM,
    }


def test_rgb_jpeg_planner_and_verifier_reject_outer_filter_parameters() -> None:
    source = _wrapped_rgb_jpeg_pdf(
        "ASCIIHexDecode", pikepdf.Array([pikepdf.Dictionary(Predictor=1), None])
    )
    reader = PdfReader(BytesIO(source))
    resources = reader.pages[0]["/Resources"]
    assert isinstance(resources, DictionaryObject)
    xobjects = resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)

    with pytest.raises(ValueError, match="outer filter parameters"):
        _rgb_dct_parameters(image, ("/ASCIIHexDecode", "/DCTDecode"))
    with pytest.raises(VerificationError, match="outer filter parameters"):
        _check_rgb_dct_parameters(image)


def test_rgb_jpeg_rejects_unqualified_outer_filter_chain() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    resources = decoder.reader.pages[0]["/Resources"]
    assert isinstance(resources, DictionaryObject)
    xobjects = resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)
    image[NameObject("/Filter")] = ArrayObject(
        [NameObject("/FlateDecode"), NameObject("/DCTDecode")]
    )

    with pytest.raises(ValueError, match="filter chain"):
        _rgb_dct_revision(image, decoder, ref, Invert(canvas="preserve"))


def test_rgb_jpeg_inverts_existing_reversed_decode() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Decode = pikepdf.Array([1, 0, 0, 1, 1, 0])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert list(pdf.pages[0].Resources.XObject.Im.Decode) == [0, 1, 1, 0, 0, 1]


@pytest.mark.parametrize("matte", [False, True])
@pytest.mark.parametrize(
    ("bits", "alpha"),
    [
        (1, b"\xc0\xc0"),
        (2, b"\xf0\xf0"),
        (4, b"\xff\xff"),
        (8, b"\xff" * 4),
        (16, b"\xff" * 8),
    ],
)
def test_rgb_jpeg_preserves_opaque_soft_mask(matte: bool, bits: int, alpha: bytes) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        mask = _image(pdf, alpha, gray=True)
        mask.Width = mask.Height = 2
        mask.BitsPerComponent = bits
        if matte:
            mask.Matte = pikepdf.Array([0.1, 0.2, 0.3])
        pdf.pages[0].Resources.XObject.Im.SMask = mask
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert original.SMask.read_raw_bytes() == updated.SMask.read_raw_bytes()
        assert list(updated.Decode) == [1, 0, 1, 0, 1, 0]


def test_rgb_jpeg_preserves_color_key_mask() -> None:
    source = _rgb_jpeg_pdf(bytes((0, 40, 80, 120, 160, 200, 255, 30, 60, 90, 130, 170)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Mask = pikepdf.Array([0, 20, 0, 50, 0, 90])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert list(original.Mask) == list(updated.Mask)
        assert list(updated.Decode) == [1, 0, 1, 0, 1, 0]


def test_rgb_jpeg_preserves_explicit_image_mask() -> None:
    source = _rgb_jpeg_pdf(bytes((0, 40, 80, 120, 160, 200, 255, 30, 60, 90, 130, 170)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Mask = pdf.make_stream(
            b"\x80\x40",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=2,
            Height=2,
            ImageMask=True,
        )
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert original.Mask.read_raw_bytes() == updated.Mask.read_raw_bytes()
        assert list(updated.Decode) == [1, 0, 1, 0, 1, 0]
        ref = ObjectRef(*original.objgen)
        updated.Mask.write(b"\x00\x40")
        altered = BytesIO()
        after.save(altered)
    changed = altered.getvalue()
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(changed, inspect_bytes(changed)),
    )
    with pytest.raises(VerificationError, match="explicit mask pixels differ"):
        _check_rgb_dct_decode(decoders, ref, Invert(canvas="preserve"))


def test_verifier_rejects_changed_rgb_jpeg_color_key_mask() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Mask = pikepdf.Array([0, 20, 0, 50, 0, 90])
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
        pdf.pages[0].Resources.XObject.Im.Mask = pikepdf.Array([0, 21, 0, 50, 0, 90])
        pdf.pages[0].Resources.XObject.Im.Decode = pikepdf.Array([1, 0, 1, 0, 1, 0])
        output = BytesIO()
        pdf.save(output)
    candidate = output.getvalue()
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(candidate, inspect_bytes(candidate)),
    )

    with pytest.raises(VerificationError, match="RGB JPEG color key mask changed"):
        _check_rgb_dct_decode(decoders, ref, Invert(canvas="preserve"))


@pytest.mark.parametrize("case", ["partial", "partial1", "partial16", "reversed"])
def test_rgb_jpeg_rejects_unqualified_soft_mask(case: str) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        alpha = (
            b"\xc0\x80"
            if case == "partial1"
            else b"\xff" * 6 + b"\xff\x80"
            if case == "partial16"
            else b"\xff\x80\xff\xff"
            if case == "partial"
            else b"\xff" * 4
        )
        mask = _image(pdf, alpha, gray=True)
        mask.Width = mask.Height = 2
        if case == "partial1":
            mask.BitsPerComponent = 1
        elif case == "partial16":
            mask.BitsPerComponent = 16
        if case == "reversed":
            mask.Decode = pikepdf.Array([1, 0])
        pdf.pages[0].Resources.XObject.Im.SMask = mask
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    with pikepdf.open(BytesIO(source)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        ref = ObjectRef(*image.objgen)
        image.Decode = pikepdf.Array([1, 0, 1, 0, 1, 0])
        output = BytesIO()
        pdf.save(output)
    candidate = output.getvalue()
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(candidate, inspect_bytes(candidate)),
    )
    with pytest.raises(VerificationError, match="RGB JPEG soft mask requires full opacity"):
        _check_rgb_dct_decode(decoders, ref, Invert(canvas="preserve"))


def test_verifier_rejects_unrevised_rgb_jpeg() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Contents.write(b"0.2 g 0 0 1 1 re f /Im Do")
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    wrong = replace(plan, object_revisions=())
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="page image was not recolored"):
        verify_transform(source, candidate, wrong)


def test_unrevised_rgb_jpeg_fails_the_pixel_contract() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)

    with pytest.raises(VerificationError, match="page image was not recolored"):
        _check_unrevised_image(decoder, ref, Invert(canvas="preserve"))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("/Width", 0),
        ("/Height", 0),
        ("/BitsPerComponent", 4),
        ("/Mask", pikepdf.Array([0])),
        ("/DecodeParms", pikepdf.Array([None, None])),
        ("/DecodeParms", pikepdf.Dictionary(ColorTransform=2)),
        ("/DecodeParms", pikepdf.Dictionary(Predictor=1)),
    ],
)
def test_rgb_jpeg_pixel_contract_rejects_invalid_source(
    key: str, value: pikepdf.Object | int
) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        image[key] = value
        ref = ObjectRef(*image.objgen)
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    decoder = IndependentContentDecoder(source, inspect_bytes(source))

    with pytest.raises(VerificationError, match="RGB JPEG"):
        _check_rgb_dct_decode((decoder, decoder), ref, Invert(canvas="preserve"))


def test_rgb_jpeg_pixel_contract_rejects_replace_operation() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    decoder = IndependentContentDecoder(source, inspect_bytes(source))
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)

    with pytest.raises(VerificationError, match="RGB JPEG image revision is unqualified"):
        _check_rgb_dct_decode((decoder, decoder), ref, Replace((0, 0, 0), (255, 255, 255)))


def test_rgb_jpeg_pixel_contract_rejects_changed_samples() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    candidate = _rgb_jpeg_pdf(bytes(reversed(range(12))))
    with pikepdf.open(BytesIO(candidate)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Decode = pikepdf.Array([1, 0, 1, 0, 1, 0])
        output = BytesIO()
        pdf.save(output)
    candidate = output.getvalue()
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    decoders = (
        IndependentContentDecoder(source, inspect_bytes(source)),
        IndependentContentDecoder(candidate, inspect_bytes(candidate)),
    )

    with pytest.raises(VerificationError, match="RGB JPEG encoded samples changed"):
        _check_rgb_dct_decode(decoders, ref, Invert(canvas="preserve"))


@pytest.mark.parametrize("policy", ["skip", "background", "protected"])
def test_image_revision_contract_rejects_unselected_uses(policy: str) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    if policy == "skip":
        plan = replace(plan, images="skip")
    elif policy == "background":
        plan = replace(plan, operation=Background((0, 0, 0)))
    uses = ({ref}, {ref} if policy == "protected" else set())

    with pytest.raises(VerificationError):
        check_image_revisions((decoder, decoder), inventory, plan, {ref}, uses)


@pytest.mark.parametrize("samples_changed", [False, True])
def test_verifier_rejects_reencoded_rgb_jpeg_samples(samples_changed: bool) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    revision = plan.object_revisions[0]
    original_samples = decode_stream_bytes(source, revision.ref)
    wrong = replace(
        plan,
        object_revisions=(
            replace(
                revision,
                decoded_sha256=hashlib.sha256(original_samples).hexdigest(),
                decoded=bytes(range(12)) if samples_changed else original_samples,
            ),
        ),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )

    with pytest.raises(VerificationError, match="JPEG encoded bytes changed"):
        verify_transform(source, candidate, wrong)


def test_rgb_jpeg_replace_remains_blocked() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))

    plan = plan_bytes(
        source, Replace((0, 0, 0), (255, 255, 255)), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_rgb_jpeg_set_color_uses_constant_decode() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    plan = plan_bytes(source, SetColor((51, 102, 204)), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        original = before.pages[0].Resources.XObject.Im
        updated = after.pages[0].Resources.XObject.Im
        assert original.read_raw_bytes() == updated.read_raw_bytes()
        assert [float(value) for value in updated.Decode] == [0.2, 0.2, 0.4, 0.4, 0.8, 0.8]


def test_rgb_jpeg_color_transform_zero_set_color_keeps_jpeg_bytes() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)), parameters=pikepdf.Dictionary(ColorTransform=0))
    plan = plan_bytes(source, SetColor((51, 102, 204)), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(source)) as before, pikepdf.open(BytesIO(candidate)) as after:
        assert (
            before.pages[0].Resources.XObject.Im.read_raw_bytes()
            == after.pages[0].Resources.XObject.Im.read_raw_bytes()
        )


@pytest.mark.parametrize(
    "decode",
    [
        b"[0.2 0.2 0.4 0.4 0.8 0.7]",
        b"[0.2 0.2 0.4 0.4 0.8]",
        b"[0.2 0.2 0.4 0.4 0.8 true]",
        b"[0.2 0.2 0.4 0.4 0.8 /Bad]",
    ],
)
def test_verifier_rejects_wrong_rgb_jpeg_constant_decode(decode: bytes) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    plan = plan_bytes(source, SetColor((51, 102, 204)), TransformPolicy(images="recolor"))
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revision, entries=(("/Decode", decode),)),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )

    with pytest.raises(VerificationError, match="constant Decode mapping"):
        verify_transform(source, candidate, wrong)


def test_verifier_rejects_partial_rgb_jpeg_decode_inversion() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    revision = plan.object_revisions[0]
    wrong = replace(
        plan,
        object_revisions=(replace(revision, entries=(("/Decode", b"[1 0 0 1 0 1]"),)),),
    )
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )

    with pytest.raises(VerificationError, match="RGB JPEG Decode mapping"):
        verify_transform(source, candidate, wrong)


def test_rgb_jpeg_rejects_unqualified_color_transform() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)), parameters=pikepdf.Dictionary(ColorTransform=2))

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("/Width", 0),
        ("/Height", 0),
        ("/BitsPerComponent", 4),
        ("/Mask", pikepdf.Array([0])),
        ("/Matte", pikepdf.Array([0, 0, 0])),
        ("/SMaskInData", 1),
        ("/Alternates", pikepdf.Array([])),
        ("/OPI", pikepdf.Dictionary()),
    ],
)
def test_rgb_jpeg_rejects_unsafe_image_metadata(
    key: str, value: pikepdf.Object | int | bool
) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im[key] = value
        output = BytesIO()
        pdf.save(output)

    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(ColorTransform=2),
        pikepdf.Dictionary(Predictor=1),
        pikepdf.Dictionary(ColorTransform=1, Predictor=1),
        pikepdf.Array([pikepdf.Dictionary(ColorTransform=1), pikepdf.Dictionary()]),
    ],
)
def test_rgb_jpeg_rejects_nonstandard_filter_parameters(
    parameters: pikepdf.Dictionary | pikepdf.Array,
) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)), parameters=parameters)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_rgb_jpeg_rejects_sample_count_mismatch() -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Width = 3
        output = BytesIO()
        pdf.save(output)

    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    "decode",
    [
        pikepdf.Array([0, 1]),
        pikepdf.Array([0, 1, 0, 1, 0, 2]),
        pikepdf.Array([0, 1, 0, 1, 0, True]),
        pikepdf.Name.Bad,
    ],
)
def test_rgb_jpeg_rejects_invalid_source_decode(decode: pikepdf.Array | pikepdf.Name) -> None:
    source = _rgb_jpeg_pdf(bytes(range(12)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Decode = decode
        output = BytesIO()
        pdf.save(output)

    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    "parameters", [pikepdf.Dictionary(ColorTransform=1), pikepdf.Dictionary(Predictor=1)]
)
def test_grayscale_jpeg_rejects_unqualified_parameters(parameters: pikepdf.Dictionary) -> None:
    source = _gray_jpeg_pdf(bytes((0, 64, 128, 255)), parameters=parameters)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_grayscale_jpeg_decoder_rejects_color_transform() -> None:
    source = _gray_jpeg_pdf(
        bytes((0, 64, 128, 255)), parameters=pikepdf.Dictionary(ColorTransform=1)
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)

    with pytest.raises(InspectionError, match="JPEG color transform is not qualified"):
        decode_stream_bytes(source, ref)


@pytest.mark.parametrize(
    "payload", [b"not a jpeg", b"\xff\xd8\xff\xd9x", b"\xff\xd8garbage\xff\xd9"]
)
def test_grayscale_jpeg_rejects_invalid_data(payload: bytes) -> None:
    source = _gray_jpeg_pdf(bytes((0, 64, 128, 255)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.write(payload, filter=pikepdf.Name.DCTDecode)
        output = BytesIO()
        pdf.save(output, compress_streams=False)

    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_grayscale_jpeg_respects_decoded_byte_limit() -> None:
    source = _gray_jpeg_pdf(bytes((0, 64, 128, 255)))
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)

    with pytest.raises(InspectionError, match="JPEG exceeds decoder byte limit"):
        decode_stream_bytes(
            source, ref, policy=InspectionPolicy(max_page_content_bytes=3, decode_work_factor=1000)
        )


def test_grayscale_jpeg_rejects_pdf_dimensions_that_disagree_with_samples() -> None:
    source = _gray_jpeg_pdf(bytes((0, 64, 128, 255)))
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.pages[0].Resources.XObject.Im.Width = 3
        output = BytesIO()
        pdf.save(output, compress_streams=False)

    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_cmyk_jpeg_image_remains_blocked() -> None:
    encoded = BytesIO()
    Image.frombytes("CMYK", (1, 1), b"\x10\x20\x30\x40").save(encoded, format="JPEG")
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(encoded.getvalue())
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = image.Height = 1
    image.BitsPerComponent = 8
    image.ColorSpace = pikepdf.Name.DeviceCMYK
    image.Filter = pikepdf.Name.DCTDecode
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)

    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
    with pytest.raises(InspectionError, match="JPEG sample format"):
        decode_stream_bytes(source, ref)


def test_image_in_single_form_recolors(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        form = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Fm.Resources.XObject.Im
        assert image.read_bytes() == b"\x87"


def test_image_in_repeated_form_recolors_once(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        form = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do /Fm Do", resources=resources)
    calls = 0
    original = image_module._recolor_image_stream

    def counted(
        stream: StreamObject, ref: ObjectRef, context: image_module._Context
    ) -> ObjectRevision | None:
        nonlocal calls
        calls += 1
        return original(stream, ref, context)

    monkeypatch.setattr(image_module, "_recolor_image_stream", counted)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert calls == 1
    assert plan.counts.images_recolored == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Fm.Resources.XObject.Im.read_bytes() == b"\x87"


def test_image_in_form_without_own_resources_recolors(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        form = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form, Im=image))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\x87"


def test_image_in_nested_form_recolors(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        inner = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
        outer = pdf.make_stream(
            b"/Inner Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Inner=inner)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=outer))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Fm.Resources.XObject.Inner.Resources.XObject.Im
        assert image.read_bytes() == b"\x87"


def test_image_in_nested_form_inherits_outer_resources(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        inner = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        outer = pdf.make_stream(
            b"/Inner Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Inner=inner, Im=image)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=outer))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Fm.Resources.XObject.Im
        assert image.read_bytes() == b"\x87"


def test_image_shared_between_page_and_form_recolors_once(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        form = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form, Im=image))

    source = content_pdf(b"/Im Do /Fm Do", resources=resources)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        xobjects = pdf.pages[0].Resources.XObject
        assert xobjects.Im.read_bytes() == b"\x87"
        assert xobjects.Fm.Resources.XObject.Im.read_bytes() == b"\x87"


def test_image_shared_by_two_forms_recolors_once(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        forms = [
            pdf.make_stream(
                b"/Im Do",
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Form,
                BBox=pikepdf.Array([0, 0, 1, 1]),
                Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
            )
            for _ in range(2)
        ]
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(F1=forms[0], F2=forms[1]))

    source = content_pdf(b"/F1 Do /F2 Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        xobjects = pdf.pages[0].Resources.XObject
        assert xobjects.F1.Resources.XObject.Im.read_bytes() == b"\x87"
        assert xobjects.F2.Resources.XObject.Im.read_bytes() == b"\x87"


def test_image_with_inherited_and_owned_form_roles_recolors_once(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"x", gray=True)
        owned = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image)),
        )
        inherited = pdf.make_stream(
            b"/Im Do",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(F1=owned, F2=inherited, Im=image))

    source = content_pdf(b"/F1 Do /F2 Do", resources=resources)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 1
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        xobjects = pdf.pages[0].Resources.XObject
        assert xobjects.Im.read_bytes() == b"\x87"
        assert xobjects.F1.Resources.XObject.Im.read_bytes() == b"\x87"


def test_image_xobject_and_inline_image_recolor_together(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x10", gray=True)))

    source = content_pdf(b"/Im Do BI /W 1 /H 1 /CS /G /BPC 8 ID \x20 EI", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 2
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)


def test_image_with_default_rgb_resource_is_blocked(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(
            ColorSpace=pikepdf.Dictionary(DefaultRGB=pikepdf.Name.DeviceRGB),
            XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x10\x20\x30")),
        )

    source = content_pdf(b"/Im Do", resources=resources)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_unfiltered_image_rejects_decoder_parameters() -> None:
    source = _unfiltered_image_pdf(
        8, pikepdf.Name.DeviceGray, (1, 1), b"x", decoder_parameters=True
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        assert "/DecodeParms" in pdf.pages[0].Resources.XObject.Im
        assert "/Filter" not in pdf.pages[0].Resources.XObject.Im
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_unfiltered_image_preserves_unfiltered_soft_mask() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    image = pdf.make_stream(b"x")
    mask = pdf.make_stream(b"\x80")
    for stream in (image, mask):
        stream.Type = pikepdf.Name.XObject
        stream.Subtype = pikepdf.Name.Image
        stream.Width = stream.Height = 1
        stream.BitsPerComponent = 8
        stream.ColorSpace = pikepdf.Name.DeviceGray
    image.SMask = mask
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
    page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output, compress_streams=False)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as revised:
        result = revised.pages[0].Resources.XObject.Im
        assert result.read_bytes() == b"\x87"
        assert result.SMask.read_bytes() == b"\x80"


@pytest.mark.parametrize(
    ("bits", "source_bytes", "expected"),
    [
        (1, b"\x5f\xa7", b"\xbf\x47"),
        (2, b"\x1b\xe4", b"\xe7\x18"),
        (4, b"\x12\x3a\xfe\xd5", b"\xed\xca\x01\x25"),
    ],
)
def test_packed_gray_recolors_each_row_and_preserves_padding(
    content_pdf: Build, bits: int, source_bytes: bytes, expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, source_bytes, bits, 3, 2)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert image.BitsPerComponent == bits


@pytest.mark.parametrize(("decode", "expected"), [([0, 1], b"\x1f"), ([1, 0], b"\xff")])
def test_packed_gray_set_color_respects_decode(
    content_pdf: Build, decode: list[int], expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x5f", 1, 3)
        image.Decode = pikepdf.Array(decode)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, SetColor((0, 0, 0)), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == expected


def test_packed_gray_rejects_unrepresentable_target(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_packed_image(pdf, b"\x5f", 1, 3)))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, SetColor((128, 128, 128)), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_packed_gray_contract_rejects_changed_padding(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_packed_image(pdf, b"\x5f", 1, 3)))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    wrong = replace(plan, object_revisions=(replace(plan.object_revisions[0], decoded=b"\xbe"),))
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="image pixels"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize("field", ["ColorSpace", "Mask", "SMask", "DecodeParms"])
def test_packed_gray_rejects_unqualified_format(content_pdf: Build, field: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x5f", 1, 3)
        if field == "ColorSpace":
            image.ColorSpace = pikepdf.Name.DeviceRGB
        elif field == "DecodeParms":
            image.DecodeParms = pikepdf.Dictionary(Predictor=2, BitsPerComponent=1)
        elif field == "Mask":
            image.Mask = pikepdf.Array([0, 2])
        else:
            image["/" + field] = pikepdf.Array([0, 1])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize("field", ["ColorSpace", "Mask", "SMask", "DecodeParms"])
def test_packed_gray_verifier_rejects_unqualified_format(content_pdf: Build, field: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x5f", 1, 3)
        if field == "ColorSpace":
            image.ColorSpace = pikepdf.Name.DeviceRGB
        elif field == "DecodeParms":
            image.DecodeParms = pikepdf.Dictionary(Predictor=2, BitsPerComponent=1)
        elif field == "Mask":
            image.Mask = pikepdf.Array([0, 2])
        else:
            image["/" + field] = pikepdf.Array([0, 1])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    stream = xobjects["/Im"]
    assert isinstance(stream, StreamObject)

    def check_format() -> None:
        if field == "SMask":
            _image_soft_mask(stream)
        elif field == "Mask":
            _image_color_key(stream, 1, 1)
        else:
            _image_format(stream)

    with pytest.raises(VerificationError):
        check_format()


def test_packed_gray_verifier_rejects_unrepresentable_target() -> None:
    with pytest.raises(VerificationError, match="not representable"):
        expected_packed_bytes(b"\x5f", (1, 3), SetColor((128, 128, 128)), ())


@pytest.mark.parametrize(
    ("bits", "source_bytes", "expected"),
    [
        (1, b"\x5f\xa7", b"\xbf\x47"),
        (2, b"\x1b\xe4", b"\xe7\x18"),
        (4, b"\x12\x3a\xfe\xd5", b"\xed\xca\x01\x25"),
    ],
)
def test_packed_indexed_recolors_with_existing_palette_entries(
    content_pdf: Build, bits: int, source_bytes: bytes, expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, source_bytes, bits, 3, 2)
        max_index = (1 << bits) - 1
        lookup = bytes(index * (255 // max_index) for index in range(max_index + 1))
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, max_index, pikepdf.String(lookup)]
        )
        image.Decode = pikepdf.Array([0, max_index])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert list(image.Decode) == [0, (1 << bits) - 1]


@pytest.mark.parametrize(
    ("bits", "lookup", "hival", "sample"),
    [
        (1, b"\x00\x40", 1, b"\x1f"),
        (2, b"\x00\xff", 1, b"\x9f"),
        (1, b"\x00\x80\xff", 2, b"\x1f"),
    ],
)
def test_packed_indexed_rejects_missing_or_unencodable_palette_target(
    content_pdf: Build, bits: int, lookup: bytes, hival: int, sample: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, sample, bits, 3)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, hival, pikepdf.String(lookup)]
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize("decode", [None, [0, 1]])
def test_packed_indexed_rgb_uses_direct_palette_without_decode_change(
    content_pdf: Build, decode: list[int] | None
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x5f", 1, 3)
        image.ColorSpace = pikepdf.Array(
            [
                pikepdf.Name.Indexed,
                pikepdf.Name.DeviceRGB,
                1,
                pikepdf.String(b"\x00\x00\x00\xff\xff\xff"),
            ]
        )
        if decode is not None:
            image.Decode = pikepdf.Array(decode)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == b"\xbf"
        assert (list(image.Decode) if "/Decode" in image else None) == decode


def test_packed_indexed_rejects_nonidentity_decode(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x5f", 1, 3)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b"\x00\xff")]
        )
        image.Decode = pikepdf.Array([1, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize(
    ("bits", "source_bytes", "expected"),
    [
        (1, b"\x5f\xa7", b"\xbf\x47"),
        (2, b"\x1b\xe4", b"\xe7\x18"),
        (4, b"\x12\x3a\xfe\xd5", b"\xed\xca\x01\x25"),
    ],
)
@pytest.mark.parametrize("indexed", [False, True])
def test_packed_image_preserves_indirect_soft_mask(
    content_pdf: Build, bits: int, source_bytes: bytes, expected: bytes, indexed: bool
) -> None:
    alpha = b"\x00\x40\x80\xff\x80\x40"

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, alpha, gray=True)
        mask.Width = 3
        mask.Height = 2
        image = _packed_image(pdf, source_bytes, bits, 3, 2)
        if indexed:
            max_index = (1 << bits) - 1
            lookup = bytes(index * (255 // max_index) for index in range(max_index + 1))
            image.ColorSpace = pikepdf.Array(
                [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, max_index, pikepdf.String(lookup)]
            )
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert image.SMask.read_bytes() == alpha


def test_packed_image_rejects_soft_mask_with_wrong_pixel_count(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x00\x40\x80\xff\x80", gray=True)
        mask.Width = 3
        mask.Height = 2
        image = _packed_image(pdf, b"\x5f\xa7", 1, 3, 2)
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize(
    "case",
    [
        (1, b"\x5f\xa7", b"\xbf\x47", [0, 1]),
        (2, b"\x1b\xe4", b"\xe7\x18", [1, 2]),
        (4, b"\x5a\x3a\x6b\x4d", b"\xa5\xca\x94\xbd", [5, 10]),
    ],
)
@pytest.mark.parametrize("indexed", [False, True])
def test_packed_image_preserves_color_key_coverage(
    content_pdf: Build,
    case: tuple[int, bytes, bytes, list[int]],
    indexed: bool,
) -> None:
    bits, source_bytes, expected, mask = case

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, source_bytes, bits, 3, 2)
        if indexed:
            max_index = (1 << bits) - 1
            lookup = bytes(index * (255 // max_index) for index in range(max_index + 1))
            image.ColorSpace = pikepdf.Array(
                [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, max_index, pikepdf.String(lookup)]
            )
        image.Mask = pikepdf.Array(mask)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert list(image.Mask) == mask


@pytest.mark.parametrize("indexed", [False, True])
def test_packed_image_handles_color_key_collision(content_pdf: Build, indexed: bool) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x1b", 2, 3)
        if indexed:
            image.ColorSpace = pikepdf.Array(
                [
                    pikepdf.Name.Indexed,
                    pikepdf.Name.DeviceGray,
                    3,
                    pikepdf.String(b"\x00\x55\xaa\xff"),
                ]
            )
        image.Mask = pikepdf.Array([0, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    if indexed:
        assert [blocker.code for blocker in plan.blockers] == [
            RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
        ]
        assert "transparency would change" in plan.blockers[0].message
    else:
        assert not plan.rejected, plan.blockers
        candidate = append_content_batch_revision(
            source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
        )
        verify_transform(source, candidate, plan)
        with pikepdf.open(BytesIO(candidate)) as pdf:
            assert list(pdf.pages[0].Resources.XObject.Im.Mask) == [3, 3]


def test_packed_image_verifier_detects_color_key_collision(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x1b", 2, 3)
        image.Mask = pikepdf.Array([0, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    stream = xobjects["/Im"]
    assert isinstance(stream, StreamObject)
    with pytest.raises(VerificationError, match="transparency differs"):
        _check_packed_image_color_key(
            _ImageExpectation(stream, b"\x1b", b"\xe7", 1, (2, 3)),
            stream,
            b"\xe7",
            Invert(canvas="preserve"),
        )


@pytest.mark.parametrize(
    ("source_mask", "candidate_mask", "after"),
    [
        (None, [0, 0], b"\x1b"),
        ([0, 0], [3, 3], b"\x1b"),
        ([0, 0], [3, 3], b"\x47"),
    ],
)
def test_packed_image_verifier_rejects_mask_or_coverage_mutation(
    content_pdf: Build, source_mask: list[int] | None, candidate_mask: list[int], after: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x1b", 2, 3)
        if source_mask is not None:
            image.Mask = pikepdf.Array(source_mask)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    original_reader = PdfReader(BytesIO(source))
    candidate_reader = PdfReader(BytesIO(source))
    original_resources = original_reader.pages[0]["/Resources"]
    candidate_resources = candidate_reader.pages[0]["/Resources"]
    assert isinstance(original_resources, DictionaryObject)
    assert isinstance(candidate_resources, DictionaryObject)
    original_xobjects = original_resources["/XObject"]
    candidate_xobjects = candidate_resources["/XObject"]
    assert isinstance(original_xobjects, DictionaryObject)
    assert isinstance(candidate_xobjects, DictionaryObject)
    original = original_xobjects["/Im"]
    candidate = candidate_xobjects["/Im"]
    assert isinstance(original, StreamObject)
    assert isinstance(candidate, StreamObject)
    candidate[NameObject("/Mask")] = ArrayObject(NumberObject(item) for item in candidate_mask)
    expectation = _ImageExpectation(original, b"\x1b", after, 1, (2, 3))

    with pytest.raises(VerificationError, match="color key"):
        _check_packed_image_color_key(expectation, candidate, after, Invert(canvas="preserve"))


@pytest.mark.parametrize(
    ("bits", "samples", "expected"),
    [(1, b"\x7f", b"\x9f"), (2, b"\x1f", b"\xe3"), (4, b"\x01\xff", b"\xfe\x0f")],
)
def test_packed_gray_color_key_moves_without_changing_padding(
    content_pdf: Build, bits: int, samples: bytes, expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, samples, bits, 3)
        image.Mask = pikepdf.Array([0, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert list(image.Mask) == [(1 << bits) - 1] * 2


@pytest.mark.parametrize(
    "case",
    [
        (1, b"\x00\x5f\x02\x48", b"\xbf\x47"),
        (2, b"\x00\x1b\x02\xc9", b"\xe7\x18"),
        (4, b"\x00\x12\x3a\x02\xec\x9b", b"\xed\xca\x01\x25"),
    ],
)
@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("predictor", [10, 14, 15])
def test_packed_png_predictor_recolors_and_drops_source_parameters(
    content_pdf: Build, case: tuple[int, bytes, bytes], indexed: bool, predictor: int
) -> None:
    bits, encoded, expected = case

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"", bits, 3, 2)
        if indexed:
            max_index = (1 << bits) - 1
            lookup = bytes(index * (255 // max_index) for index in range(max_index + 1))
            image.ColorSpace = pikepdf.Array(
                [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, max_index, pikepdf.String(lookup)]
            )
        image.write(zlib.compress(encoded), filter=pikepdf.Name.FlateDecode)
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=3, Colors=1, BitsPerComponent=bits
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert "/DecodeParms" not in image


@pytest.mark.parametrize("predictor", [10, 15])
def test_packed_png_predictor_rejects_decoder_disagreement(
    content_pdf: Build, predictor: int
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"", 4, 3, 2)
        image.write(
            zlib.compress(b"\x01\x12\x28\x02\xec\x9b"),
            filter=pikepdf.Name.FlateDecode,
        )
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=3, Colors=1, BitsPerComponent=4
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert plan.rejected
    assert "decoders disagree" in plan.blockers[0].message


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(Predictor=2, Columns=3, Colors=1, BitsPerComponent=2),
        pikepdf.Dictionary(Predictor=15, Columns=2, Colors=1, BitsPerComponent=2),
        pikepdf.Dictionary(Predictor=15, Columns=3, Colors=2, BitsPerComponent=2),
        pikepdf.Dictionary(Predictor=15, Columns=3, Colors=1, BitsPerComponent=8),
        pikepdf.Dictionary(Predictor=15, Columns=3, Colors=1),
    ],
)
def test_packed_predictor_rejects_unqualified_parameters(
    content_pdf: Build, parameters: pikepdf.Dictionary
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"\x1b\xe4", 2, 3, 2)
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    stream = xobjects["/Im"]
    assert isinstance(stream, StreamObject)
    with pytest.raises(VerificationError):
        _image_format(stream)


def _encode(samples: bytes, filters: tuple[str, ...]) -> bytes:
    encoded = samples
    for name in reversed(filters):
        if name == "FlateDecode":
            encoded = zlib.compress(encoded)
        elif name == "LZWDecode":
            codes = (256, *(int(value) for value in encoded), 257)
            bits = "".join(f"{code:09b}" for code in codes)
            encoded = int(bits.ljust((len(bits) + 7) // 8 * 8, "0"), 2).to_bytes(
                (len(bits) + 7) // 8, "big"
            )
        elif name == "RunLengthDecode":
            chunks = (encoded[index : index + 128] for index in range(0, len(encoded), 128))
            encoded = b"".join(bytes((len(chunk) - 1,)) + chunk for chunk in chunks) + b"\x80"
        elif name == "ASCII85Decode":
            encoded = base64.a85encode(encoded) + b"~>"
        elif name == "ASCIIHexDecode":
            encoded = encoded.hex().encode("ascii") + b">"
    return encoded


@pytest.mark.parametrize(
    "filters",
    [
        ("FlateDecode",),
        ("LZWDecode",),
        ("RunLengthDecode",),
        ("ASCII85Decode",),
        ("ASCIIHexDecode",),
        ("ASCII85Decode", "FlateDecode"),
        ("ASCIIHexDecode", "LZWDecode"),
        ("RunLengthDecode", "FlateDecode"),
    ],
)
def test_lossless_image_filter_chains_recolor_and_verify(
    content_pdf: Build, filters: tuple[str, ...]
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x0a", gray=True)
        filter_value = (
            pikepdf.Name("/" + filters[0])
            if len(filters) == 1
            else pikepdf.Array([pikepdf.Name("/" + item) for item in filters])
        )
        image.write(_encode(b"\x0a", filters), filter=filter_value)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xf5"


@pytest.mark.parametrize(
    ("predictor", "gray", "encoded", "expected"),
    [
        (2, True, b"\x10\x10", b"\xef\xdf"),
        (10, True, b"\x00\x10\x20", b"\xef\xdf"),
        (11, True, b"\x01\x10\x10", b"\xef\xdf"),
        (12, True, b"\x02\x10\x20", b"\xef\xdf"),
        (13, True, b"\x03\x10\x18", b"\xef\xdf"),
        (14, True, b"\x04\x10\x10", b"\xef\xdf"),
        (15, True, b"\x01\x10\x10", b"\xef\xdf"),
        (2, False, b"\x10\x20\x30\x30\x30\x30", b"\xef\xdf\xcf\xbf\xaf\x9f"),
        (14, False, b"\x04\x10\x20\x30\x30\x30\x30", b"\xef\xdf\xcf\xbf\xaf\x9f"),
        (15, False, b"\x01\x10\x20\x30\x30\x30\x30", b"\xef\xdf\xcf\xbf\xaf\x9f"),
    ],
)
def test_predicted_flate_image_recolors_without_stale_parameters(
    content_pdf: Build, predictor: int, gray: bool, encoded: bytes, expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x10\x20" if gray else b"\x10\x20\x30\x40\x50\x60", gray=gray)
        image.Width = 2
        image.write(zlib.compress(encoded), filter=pikepdf.Name.FlateDecode)
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=2, Colors=1 if gray else 3, BitsPerComponent=8
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert "/DecodeParms" not in image


@pytest.mark.parametrize(
    ("predictor", "encoded"),
    [(2, b"\x10\x10"), (10, b"\x00\x10\x20"), (15, b"\x01\x10\x10")],
)
def test_predicted_lzw_image_recolors_without_stale_parameters(
    content_pdf: Build, predictor: int, encoded: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x10\x20", gray=True)
        image.Width = 2
        image.write(_encode(encoded, ("LZWDecode",)), filter=pikepdf.Name.LZWDecode)
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=2, Colors=1, BitsPerComponent=8, EarlyChange=1
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == b"\xef\xdf"
        assert "/DecodeParms" not in image


@pytest.mark.parametrize("predictor", [10, 15])
def test_packed_lzw_png_predictor_recolors(content_pdf: Build, predictor: int) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, b"", 2, 3, 2)
        image.write(_encode(b"\x00\x1b\x02\xc9", ("LZWDecode",)), filter=pikepdf.Name.LZWDecode)
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=3, Colors=1, BitsPerComponent=2
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xe7\x18"


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(Predictor=9),
        pikepdf.Dictionary(Predictor=2, Columns=2, Colors=1, BitsPerComponent=4),
        pikepdf.Dictionary(Predictor=15, Columns=3, Colors=1, BitsPerComponent=8),
        pikepdf.Dictionary(Predictor=15, Columns=2, Colors=1, BitsPerComponent=8, EarlyChange=0),
        pikepdf.Dictionary(Predictor=1, Columns=2),
    ],
)
def test_lzw_image_rejects_unqualified_predictor_parameters(
    content_pdf: Build, parameters: pikepdf.Dictionary
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x10\x20", gray=True)
        image.Width = 2
        image.write(b"invalid", filter=pikepdf.Name.LZWDecode)
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize(
    ("predictor", "columns", "colors", "bits"),
    [(2, 3, 3, 8), (2, 2, 1, 8), (15, 2, 3, 4), (12, 2, 3, 8)],
)
def test_predicted_image_rejects_unqualified_geometry(
    content_pdf: Build, predictor: int, columns: int, colors: int, bits: int
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x10\x20\x30\x40\x50\x60")
        image.Width = 2
        image.DecodeParms = pikepdf.Dictionary(
            Predictor=predictor, Columns=columns, Colors=colors, BitsPerComponent=bits
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize("codec", ["FlateDecode", "LZWDecode"])
def test_image_accepts_explicit_default_codec_parameters(content_pdf: Build, codec: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.write(_encode(b"\x20", (codec,)), filter=pikepdf.Name("/" + codec))
        image.DecodeParms = (
            pikepdf.Dictionary(Predictor=2)
            if codec == "FlateDecode"
            else pikepdf.Dictionary(Predictor=1, EarlyChange=1)
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xdf"


@pytest.mark.parametrize(
    "parameters",
    [
        pikepdf.Dictionary(Predictor=2, Rows=1),
        pikepdf.Dictionary(Predictor=1, Colors=2),
        pikepdf.Dictionary(Predictor=True),
    ],
)
def test_image_rejects_unqualified_predictor_parameters(
    content_pdf: Build, parameters: pikepdf.Dictionary
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_identity_predictor_accepts_explicit_image_dimensions(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.DecodeParms = pikepdf.Dictionary(Predictor=1, Columns=1, Colors=1, BitsPerComponent=8)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xdf"


@pytest.mark.parametrize("field", ["Predictor", "Columns", "Colors", "BitsPerComponent"])
def test_image_accepts_indirect_predictor_integer(content_pdf: Build, field: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        parameters = pikepdf.Dictionary(Predictor=1, Columns=1, Colors=1, BitsPerComponent=8)
        key = f"/{field}"
        parameters[key] = pdf.make_indirect(pikepdf.Integer(int(parameters[key])))
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xdf"


@pytest.mark.parametrize("field", ["Predictor", "Columns", "Colors", "BitsPerComponent"])
def test_image_rejects_boolean_predictor_parameters(content_pdf: Build, field: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        parameters = pikepdf.Dictionary(Predictor=2, Columns=1, Colors=1, BitsPerComponent=8)
        parameters["/" + field] = True
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_lzw_image_rejects_boolean_early_change(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.write(_encode(b"\x20", ("LZWDecode",)), filter=pikepdf.Name.LZWDecode)
        image.DecodeParms = pikepdf.Dictionary(Predictor=1, EarlyChange=True)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize(
    ("codec", "parameters"),
    [
        ("FlateDecode", pikepdf.Dictionary(Predictor=9)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=2, Columns=3)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=2, Colors=2)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=2, BitsPerComponent=4)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=2, Rows=1)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=1, Colors=2)),
        ("FlateDecode", pikepdf.Dictionary(Predictor=True)),
        ("LZWDecode", pikepdf.Dictionary(EarlyChange=0)),
        ("LZWDecode", pikepdf.Dictionary(EarlyChange=True)),
        ("LZWDecode", pikepdf.Dictionary(Predictor=9)),
        ("LZWDecode", pikepdf.Dictionary(Predictor=15, Columns=2)),
        ("LZWDecode", pikepdf.Dictionary(Predictor=1, Columns=2)),
        ("RunLengthDecode", pikepdf.Dictionary(Predictor=1)),
    ],
)
def test_image_verifier_independently_rejects_unqualified_filter_parameters(
    content_pdf: Build, codec: str, parameters: pikepdf.Dictionary
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.write(b"encoded", filter=pikepdf.Name("/" + codec))
        image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    stream = xobjects["/Im"]
    assert isinstance(stream, StreamObject)
    with pytest.raises(VerificationError):
        _image_format(stream)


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


@pytest.mark.parametrize(
    ("images", "count"),
    [
        (b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI", 1),
        (b"BI /W 4 /H 1 /CS /G /BPC 8 ID EI x EI", 1),
        (
            b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI BI /W 1 /H 1 /CS /G /BPC 8 ID y EI",
            2,
        ),
    ],
)
def test_skip_preserves_inline_image_while_recoloring_later_paint(
    content_pdf: Build, images: bytes, count: int
) -> None:
    content = images + b" 0.2 g 0 0 1 1 re f"
    source = content_pdf(content)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected
    assert plan.counts.images_skipped == count
    assert plan.counts.paints_changed == 1
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        actual = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert images in actual
    assert b"0.2 g" not in actual


@pytest.mark.parametrize("space", [b"/CMYK", b"/DeviceCMYK"])
def test_skip_preserves_cmyk_inline_image(content_pdf: Build, space: bytes) -> None:
    image = b"BI /W 1 /H 1 /CS " + space + b" /BPC 8 ID \x10\x20\x30\x40 EI"
    source = content_pdf(image + b" 0.2 g 0 0 1 1 re f")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_skipped == 1
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    parsed = scan_inline_images(content)[0]
    assert parsed.family == "DeviceCMYK"
    assert parsed.data == b"\x10\x20\x30\x40"
    assert b"0.8 g" in content


def test_recolor_rejects_cmyk_inline_image(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /CMYK /BPC 8 ID abcd EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    ("space", "bits", "data"),
    [
        (b"[/I /G 1 <00ff>]", 1, b"\x40"),
        (b"[/Indexed /DeviceRGB 0 (abc)]", 8, b"\x00"),
        (b"[/Indexed /DeviceCMYK 0 <01020304>]", 8, b"\x00"),
    ],
)
def test_skip_preserves_indexed_inline_image(
    content_pdf: Build, space: bytes, bits: int, data: bytes
) -> None:
    image = b"BI /W 1 /H 1 /CS " + space + b" /BPC " + str(bits).encode() + b" ID " + data + b" EI"
    source = content_pdf(image + b" 0.2 g 0 0 1 1 re f")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    parsed = scan_inline_images(content)[0]
    assert parsed.family == "Indexed"
    assert parsed.data == data
    assert b"0.8 g" in content


@pytest.mark.parametrize(
    ("bits", "before", "after"), [(8, b"\x00\x01", b"\x01\x00"), (1, b"\x40", b"\x80")]
)
def test_recolor_indexed_inline_image_with_existing_palette_colors(
    content_pdf: Build, bits: int, before: bytes, after: bytes
) -> None:
    image = (
        b"BI /W 2 /H 1 /CS [/I /G 1 <00ff>] /BPC "
        + str(bits).encode("ascii")
        + b" ID "
        + before
        + b" EI"
    )
    source = content_pdf(image)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == after


@pytest.mark.parametrize(
    ("space", "bits", "encoded", "expected"),
    [
        (pikepdf.Name.DeviceGray, 8, b"00>", b"FF>"),
        (
            pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, b"\x00\xff"]),
            1,
            b"40>",
            b"80>",
        ),
    ],
)
def test_named_inline_device_and_indexed_resources_recolor(
    content_pdf: Build, space: pikepdf.Object, bits: int, encoded: bytes, expected: bytes
) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=space))

    source = content_pdf(
        b"BI /W "
        + (b"1" if bits == 8 else b"2")
        + b" /H 1 /CS /R1 /BPC "
        + str(bits).encode("ascii")
        + b" /F /AHx ID "
        + encoded
        + b" EI",
        resources=resources,
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == expected


@pytest.mark.parametrize("space", [None, pikepdf.Name.DeviceCMYK])
def test_named_inline_resource_must_be_supported(
    content_pdf: Build, space: pikepdf.Name | None
) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        colors = pikepdf.Dictionary(R1=space) if space is not None else pikepdf.Dictionary()
        return pikepdf.Dictionary(ColorSpace=colors)

    source = content_pdf(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_named_inline_verifier_rejects_wrong_pixels(content_pdf: Build) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceGray))

    source = content_pdf(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    (revision,) = plan.revisions
    wrong_patch = replace(revision.patches[0], replacement=b"00>")
    wrong = replace(plan, revisions=(replace(revision, patches=(wrong_patch,)),))
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    ("resource", "bits", "width", "encoded"),
    [
        (pikepdf.Name.DeviceRGB, 1, 1, b"00>"),
        (
            pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceCMYK, 0, b"\x00\x00\x00\x00"]),
            8,
            1,
            b"00>",
        ),
        (pikepdf.Dictionary(Foo=1), 8, 1, b"00>"),
        (pikepdf.Name.DeviceGray, 8, 4_194_305, b"00>"),
    ],
)
def test_named_inline_recolor_rejects_unqualified_resource_shape(
    content_pdf: Build, resource: pikepdf.Object, bits: int, width: int, encoded: bytes
) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=resource))

    source = content_pdf(
        b"BI /W "
        + str(width).encode("ascii")
        + b" /H 1 /CS /R1 /BPC "
        + str(bits).encode("ascii")
        + b" /F /AHx ID "
        + encoded
        + b" EI",
        resources=resources,
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_named_inline_in_form_uses_own_resources(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceGray)),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        form = pdf.pages[0].Resources.XObject.Fm
        assert scan_inline_images(form.read_bytes())[0].data == b"FF>"


def test_named_inline_in_form_without_own_resources_stays_blocked(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Fm=form),
            ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceGray),
        )

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_named_inline_uses_inherited_page_resources(content_pdf: Build) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceGray))

    source = content_pdf(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI", resources=resources)
    with pikepdf.open(BytesIO(source)) as pdf:
        page = pdf.pages[0].obj
        page.Parent.Resources = page.Resources
        del page.Resources
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)


def test_named_inline_without_page_resources_is_rejected(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI")
    with pikepdf.open(BytesIO(source)) as pdf:
        del pdf.pages[0].obj.Resources
        output = BytesIO()
        pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


@pytest.mark.parametrize(
    ("palette", "sample", "decode"),
    [
        (b"<0010>", b"\x00", b""),
        (b"<00ff>", b"\x02", b""),
        (b"<00ff>", b"\x00", b" /D [0 1]"),
    ],
)
def test_recolor_indexed_inline_rejects_unrepresentable_or_ambiguous_samples(
    content_pdf: Build, palette: bytes, sample: bytes, decode: bytes
) -> None:
    image = (
        b"BI /W 1 /H 1 /CS [/I /G 1 " + palette + b"] /BPC 8" + decode + b" ID " + sample + b" EI"
    )
    source = content_pdf(image)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


def test_packed_indexed_inline_rejects_target_outside_bit_depth(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS [/I /G 2 <0080ff>] /BPC 1 ID \x00 EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in plan.blockers}


_SPLIT_OPERANDS = (
    b"/P <</MCID",
    b" 0 >>BDC 0.2 g BT /F1 1 Tf [(a)",
    b" 5 (b)] TJ ET EMC BI /W 1 /H 1 /CS /G /BPC 8 ID \x20 EI",
)


@pytest.mark.parametrize("images", ["skip", "recolor"])
def test_inline_verification_reads_page_streams_as_one_content(
    content_pdf: Build, images: ImagePolicy
) -> None:
    source = content_pdf(*_SPLIT_OPERANDS)

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images=images))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"\n".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == (b"\xdf" if images == "recolor" else b"\x20")


def test_inline_verification_rejects_wrong_samples_after_split_operands(
    content_pdf: Build,
) -> None:
    source = content_pdf(*_SPLIT_OPERANDS)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    revisions = tuple(
        replace(
            revision,
            patches=tuple(
                replace(patch, replacement=b"\xde") if patch.replacement == b"\xdf" else patch
                for patch in revision.patches
            ),
        )
        for revision in plan.revisions
    )
    assert revisions != plan.revisions
    wrong = replace(plan, revisions=revisions)
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


def test_recolor_rejects_indexed_inline_image(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS [/I /G 0 (x)] /BPC 8 ID x EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


_JPEG_ENVELOPE = (
    b"\xff\xd8\xff\xe0\x00\x06\xff\xd9EI\xff\xda\x00\x02\x10\xff\x00\x20\xff\xd0\x30\xff\xd9"
)
_PROGRESSIVE_JPEG_ENVELOPE = (
    b"\xff\xd8\xff\xda\x00\x02\x10\xff\xc4\x00\x02\xff\xda\x00\x02\x20\xff\xd9"
)


@pytest.mark.parametrize("filter_name", [b"/DCT", b"/DCTDecode", b"[/DCT]"])
def test_skip_preserves_dct_inline_image(content_pdf: Build, filter_name: bytes) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F "
        + filter_name
        + b" ID "
        + _JPEG_ENVELOPE
        + b" EI 0.2 g 0 0 1 1 re f"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_skipped == 1
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == _JPEG_ENVELOPE
    assert b"0.8 g" in content


def test_recolor_rejects_dct_inline_image(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + _JPEG_ENVELOPE + b" EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_inline_parser_follows_multiple_jpeg_scans() -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + _PROGRESSIVE_JPEG_ENVELOPE + b" EI"

    assert scan_inline_images(content)[0].data == _PROGRESSIVE_JPEG_ENVELOPE


def test_inline_parser_rejects_invalid_chained_jpeg() -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] ID 00> EI"

    with pytest.raises(ValueError, match="JPEG"):
        scan_inline_images(content)


def test_inline_parser_rejects_chained_jpeg_with_trailing_data() -> None:
    encoded = (_JPEG_ENVELOPE + b"x").hex().encode() + b">"
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] ID " + encoded + b" EI"

    with pytest.raises(ValueError, match="trailing data"):
        scan_inline_images(content)


@pytest.mark.parametrize(
    ("filters", "payload"),
    [
        (b"[/AHx /DCT]", _JPEG_ENVELOPE.hex().encode() + b">"),
        (b"[/A85 /DCT]", base64.a85encode(_JPEG_ENVELOPE) + b"~>"),
        (b"[/RL /DCT]", bytes((len(_JPEG_ENVELOPE) - 1,)) + _JPEG_ENVELOPE + b"\x80"),
        (
            b"[/AHx /RL /DCT]",
            (bytes((len(_JPEG_ENVELOPE) - 1,)) + _JPEG_ENVELOPE + b"\x80").hex().encode() + b">",
        ),
    ],
)
def test_skip_preserves_wrapped_dct_inline_image(
    content_pdf: Build, filters: bytes, payload: bytes
) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F " + filters + b" ID " + payload + b" EI 0.2 g 0 0 1 1 re f"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == payload
    assert b"0.8 g" in content


@pytest.mark.parametrize("parameters", [b"/DP", b"/DecodeParms"])
@pytest.mark.parametrize("transform", [0, 1])
def test_skip_preserves_dct_color_transform(
    content_pdf: Build, parameters: bytes, transform: int
) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
        + parameters
        + b" << /ColorTransform "
        + str(transform).encode()
        + b" >> ID "
        + _JPEG_ENVELOPE
        + b" EI 0.2 g 0 0 1 1 re f"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.params_present
    assert image.data == _JPEG_ENVELOPE


@pytest.mark.parametrize("prefix", [b"", b"/DP [null << /ColorTransform 1 >>] "])
def test_skip_preserves_wrapped_dct_parameters(content_pdf: Build, prefix: bytes) -> None:
    encoded = _JPEG_ENVELOPE.hex().encode() + b">"
    header = b"BI /W 1 /H 1 /CS /G /BPC 8 "
    if prefix:
        header += prefix + b"/F [/AHx /DCT] "
    else:
        header += b"/F [/AHx /DCT] /DP [null << /ColorTransform 0 >>] "
    source = content_pdf(header + b"ID " + encoded + b" EI 0.2 g 0 0 1 1 re f")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == encoded


@pytest.mark.parametrize("parameters", [b"null", b"[null null]", b"<< >>", b"[null << >>]"])
def test_skip_preserves_default_dct_parameters(content_pdf: Build, parameters: bytes) -> None:
    wrapped = parameters.startswith(b"[")
    filters = b"[/AHx /DCT]" if wrapped else b"/DCT"
    encoded = _JPEG_ENVELOPE.hex().encode() + b">" if wrapped else _JPEG_ENVELOPE
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F "
        + filters
        + b" /DP "
        + parameters
        + b" ID "
        + encoded
        + b" EI 0.2 g 0 0 1 1 re f"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)


@pytest.mark.parametrize("parameters", [b"null", b"[null null]"])
def test_recolor_inline_with_null_predictor_parameters(
    content_pdf: Build, parameters: bytes
) -> None:
    wrapped = parameters.startswith(b"[")
    filters = b"[/AHx /Fl]" if wrapped else b"/Fl"
    encoded = zlib.compress(b"\x20")
    if wrapped:
        encoded = encoded.hex().encode() + b">"
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F "
        + filters
        + b" /DP "
        + parameters
        + b" ID "
        + encoded
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)


@pytest.mark.parametrize("wrapped", [False, True])
def test_recolor_inline_identity_predictor_with_explicit_dimensions(
    content_pdf: Build, wrapped: bool
) -> None:
    encoded = zlib.compress(b"\x20")
    filters = b"/Fl"
    parameters = b"<< /Predictor 1 /Columns 1 /Colors 1 /BitsPerComponent 8 >>"
    if wrapped:
        filters = b"[/AHx /Fl]"
        parameters = b"[null " + parameters + b"]"
        encoded = encoded.hex().encode() + b">"
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F "
        + filters
        + b" /DP "
        + parameters
        + b" ID "
        + encoded
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)


@pytest.mark.parametrize(
    "parameters",
    [
        b"[<< /ColorTransform 0 >>]",
        b"[<< /ColorTransform 0 >> null]",
        b"[null << /Predictor 1 >>]",
        b"[null << /ColorTransform 2 >>]",
    ],
)
def test_inline_parser_rejects_invalid_wrapped_dct_parameters(parameters: bytes) -> None:
    encoded = _JPEG_ENVELOPE.hex().encode() + b">"
    content = (
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] /DP " + parameters + b" ID " + encoded + b" EI"
    )

    with pytest.raises(ValueError, match="JPEG DecodeParms"):
        scan_inline_images(content)


@pytest.mark.parametrize(
    "parameters",
    [
        b"<< /ColorTransform 2 >>",
        b"<< /Predictor 1 >>",
    ],
)
def test_inline_parser_rejects_invalid_dct_parameters(parameters: bytes) -> None:
    content = (
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT /DP " + parameters + b" ID " + _JPEG_ENVELOPE + b" EI"
    )

    with pytest.raises(ValueError, match="JPEG DecodeParms"):
        scan_inline_images(content)


@pytest.mark.parametrize("parameters", [b"<< /ColorTransform 0 >>", b"null"])
def test_inline_parser_rejects_direct_parameters_for_chained_dct(parameters: bytes) -> None:
    encoded = _JPEG_ENVELOPE.hex().encode() + b">"
    content = (
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] /DP " + parameters + b" ID " + encoded + b" EI"
    )

    with pytest.raises(ValueError, match="JPEG DecodeParms"):
        scan_inline_images(content)


def test_inline_parser_rejects_decode_parameters_without_filter() -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /DP << /Predictor 1 >> ID x EI"

    with pytest.raises(ValueError, match="DecodeParms is unsupported"):
        scan_inline_images(content)


@pytest.mark.parametrize(
    "encoded",
    [
        b"x",
        _JPEG_ENVELOPE[:8],
        _JPEG_ENVELOPE[:-2],
        b"\xff\xd8\xff\xe0\x00\x01\xff\xda\x00\x02\xff\xd9",
        b"\xff\xd8\xff\xd9",
        b"\xff\xd8x",
        b"\xff\xd8\xff\x00",
        b"\xff\xd8\xff\xd0",
        b"\xff\xd8\xff\xe0\x00",
        b"\xff\xd8\xff\xe0\x00\x08\x10",
        b"\xff\xd8\xff",
        b"\xff\xd8\xff\xff",
        b"\xff\xd8\xff\xda\x00\x02\x10\xff\xff",
    ],
)
def test_inline_parser_rejects_malformed_jpeg(encoded: bytes) -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + encoded + b" EI"

    with pytest.raises(ValueError, match="JPEG"):
        scan_inline_images(content)


@pytest.mark.parametrize(
    "header",
    [
        b"/CS /G /BPC 4",
        b"/CS [/I /G 0 (x)] /BPC 8",
        b"/IM true",
    ],
)
def test_inline_parser_rejects_unqualified_jpeg_header(header: bytes) -> None:
    content = b"BI /W 1 /H 1 " + header + b" /F /DCT ID " + _JPEG_ENVELOPE + b" EI"

    with pytest.raises(ValueError, match="JPEG"):
        scan_inline_images(content)


def test_recolor_inline_rgb_preserves_later_paint(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /RGB /BPC 8 ID xyz EI 0.5 g 0 0 1 1 re f")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 1
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert b"BI /W 1 /H 1 /CS /RGB /BPC 8 ID \x87\x86\x85 EI" in content
    assert b"0.5 g 0 0 1 1 re f" in content


def test_recolor_multiple_inline_images_and_later_color(content_pdf: Build) -> None:
    source = content_pdf(
        b"BI /W 4 /H 1 /CS /G /BPC 8 ID EI x EI "
        b"BI /W 1 /H 1 /CS /RGB /BPC 8 ID \x10\x20\x30 EI "
        b"0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 2
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert b"ID \xba\xb6\xdf\x87 EI" in content
    assert b"ID \xef\xdf\xcf EI" in content
    assert b"0.8 g" in content


def test_inline_gray_rejects_non_gray_target(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    plan = plan_bytes(source, SetColor((255, 0, 0)), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (SetColor((0, 0, 0)), b"\x00\x00\x00"),
        (Replace((120, 121, 122), (255, 0, 0)), b"\xff\x00\x00"),
    ],
)
def test_inline_rgb_supports_assignment_and_replace(
    content_pdf: Build, operation: SetColor | Replace, expected: bytes
) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /RGB /BPC 8 ID xyz EI")
    plan = plan_bytes(source, operation, TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert b"ID " + expected + b" EI" in content


@pytest.mark.parametrize(
    ("filter_name", "encoded", "expected"),
    [
        ("AHx", b"78797A>", b"878685>"),
        ("A85", base64.a85encode(b"xyz") + b"~>", base64.a85encode(b"\x87\x86\x85") + b"~>"),
        ("RL", b"\x02xyz\x80", b"\x02\x87\x86\x85\x80"),
    ],
)
def test_recolor_self_terminating_inline_filter(
    content_pdf: Build, filter_name: str, encoded: bytes, expected: bytes
) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /RGB /BPC 8 /F /"
        + filter_name.encode("ascii")
        + b" ID "
        + encoded
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert b"ID " + expected + b" EI" in content
    assert b"0.8 g" in content


def test_run_length_inline_data_may_contain_ei(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 4 /H 1 /CS /G /BPC 8 /F /RL ID \x03EI x\x80 EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert b"ID \x03\xba\xb6\xdf\x87\x80 EI" in content


@pytest.mark.parametrize(("space", "samples"), [(b"/G", b"x"), (b"/RGB", b"xyz")])
def test_recolor_flate_inline_image(content_pdf: Build, space: bytes, samples: bytes) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS "
        + space
        + b" /BPC 8 /F /Fl ID "
        + zlib.compress(samples)
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert zlib.decompress(image.data) == bytes(255 - sample for sample in samples)
    assert b"0.8 g" in content


@pytest.mark.parametrize(
    ("bits", "samples", "expected"),
    [
        (1, b"\xa5\x5f", b"\x45\xbf"),
        (2, b"\x1b\xe4", b"\xe7\x18"),
        (4, b"\x12\x3f\xab\xc7", b"\xed\xcf\x54\x37"),
    ],
)
@pytest.mark.parametrize("flate", [False, True])
def test_recolor_packed_gray_inline_rows(
    content_pdf: Build, bits: int, samples: bytes, expected: bytes, flate: bool
) -> None:
    encoded = zlib.compress(samples) if flate else samples
    filter_token = b" /F /Fl" if flate else b""
    source = content_pdf(
        b"BI /W 3 /H 2 /CS /G /BPC "
        + str(bits).encode("ascii")
        + filter_token
        + b" ID "
        + encoded
        + b" EI"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    result = scan_inline_images(content)[0]
    assert (zlib.decompress(result.data) if flate else result.data) == expected


def test_packed_gray_inline_rejects_unrepresentable_target(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 2 ID \x40 EI")
    plan = plan_bytes(
        source,
        Replace((85, 85, 85), (128, 128, 128)),
        TransformPolicy(images="recolor"),
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_packed_gray_inline_verifier_rejects_changed_padding(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 3 /H 2 /CS /G /BPC 1 ID \xa5\x5f EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    revision = plan.revisions[0]
    wrong = replace(
        plan,
        revisions=(
            replace(revision, patches=(replace(revision.patches[0], replacement=b"\x40\xbf"),)),
        ),
    )
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    ("mask", "filter_name", "payload"),
    [
        (b"/IM", b"", b"\xa5\x5f"),
        (b"/ImageMask", b"/F /Fl", zlib.compress(b"\xa5\x5f")),
    ],
)
def test_skip_preserves_fixed_length_inline_stencil(
    content_pdf: Build, mask: bytes, filter_name: bytes, payload: bytes
) -> None:
    source = content_pdf(
        b"BI /W 3 /H 2 "
        + mask
        + b" true "
        + filter_name
        + b" ID "
        + payload
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.stencil
    assert image.data == payload
    assert b"0.8 g" in content


def test_recolor_inline_stencil_uses_recolored_fill(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 g BI /W 3 /H 2 /IM true ID \xa5\x5f EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == b"\xa5\x5f"
    assert b"0.8 g" in content


@pytest.mark.parametrize("extra", [b"/BPC 8", b"/CS /G", b"/ImageMask true"])
def test_inline_stencil_rejects_conflicting_header(content_pdf: Build, extra: bytes) -> None:
    source = content_pdf(b"BI /W 3 /H 2 /IM true " + extra + b" ID \xa5\x5f EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert RejectionCode.UNSUPPORTED_INLINE_IMAGE in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize("decode", [b"/D [1 0]", b"/Decode [0 1]"])
def test_skip_preserves_inline_decode_array(content_pdf: Build, decode: bytes) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 " + decode + b" ID x EI 0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.decode_present
    assert image.data == b"x"
    assert b"0.8 g" in content


@pytest.mark.parametrize(
    ("header", "samples", "target", "expected"),
    [
        (b"/CS /G /BPC 8 /D [1 0]", b"x", (0, 0, 0), b"\xff"),
        (b"/CS /G /BPC 8 /Decode [0 1]", b"x", (0, 0, 0), b"\x00"),
        (b"/CS /RGB /BPC 8 /D [1 0 0 1 1 0]", b"xyz", (0, 0, 0), b"\xff\x00\xff"),
        (b"/CS /G /BPC 2 /D [1 0]", b"\x1b", (0, 0, 0), b"\xdb"),
    ],
)
def test_recolor_inline_decode_array(
    content_pdf: Build, header: bytes, samples: bytes, target: tuple[int, int, int], expected: bytes
) -> None:
    source = content_pdf(b"BI /W 1 /H 1 " + header + b" ID " + samples + b" EI")
    plan = plan_bytes(source, SetColor(target), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert scan_inline_images(content)[0].data == expected


def test_recolor_rejects_unqualified_inline_decode_array(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /D [0.2 0.8] ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize("decode", [b"/D [1]", b"/D [1 0 1 0]", b"/D [true false]"])
def test_inline_decode_array_rejects_invalid_values(content_pdf: Build, decode: bytes) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 " + decode + b" ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert RejectionCode.UNSUPPORTED_INLINE_IMAGE in {blocker.code for blocker in plan.blockers}


def test_explicit_false_inline_image_mask_recolors(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /IM false /CS /G /BPC 8 ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert not image.stencil
    assert image.data == b"\x87"


@pytest.mark.parametrize("parameters", [b"/DP", b"/DecodeParms"])
def test_skip_preserves_inline_decode_parameters(content_pdf: Build, parameters: bytes) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl "
        + parameters
        + b" << /Predictor 1 /Columns 1 >> ID "
        + zlib.compress(b"x")
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="skip"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.params_present
    assert zlib.decompress(image.data) == b"x"


@pytest.mark.parametrize(
    ("predictor", "encoded_samples"),
    [
        (1, b"\x00\x40\x80\xff"),
        (2, b"\x00\x40\x80\x7f"),
        (10, b"\x00\x00\x40\x00\x80\xff"),
        (11, b"\x01\x00\x40\x01\x80\x7f"),
        (12, b"\x02\x00\x40\x02\x80\xbf"),
        (13, b"\x03\x00\x40\x03\x80\x9f"),
        (14, b"\x04\x00\x40\x04\x80\x7f"),
        (15, b"\x00\x00\x40\x00\x80\xff"),
    ],
)
def test_recolor_inline_flate_predictor(
    content_pdf: Build, predictor: int, encoded_samples: bytes
) -> None:
    header = (
        b"BI /W 2 /H 2 /CS /G /BPC 8 /F /Fl /DP << /Predictor "
        + str(predictor).encode()
        + (b" >> ID " if predictor == 1 else b" /Columns 2 /Colors 1 /BitsPerComponent 8 >> ID ")
    )
    source = content_pdf(header + zlib.compress(encoded_samples) + b" EI")

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.predictor == predictor
    assert decode_inline_samples(image, max_lzw_clear_codes=1024) == b"\xff\xbf\x7f\x00"


def test_recolor_packed_inline_png_predictor_preserves_padding(content_pdf: Build) -> None:
    source = content_pdf(
        b"BI /W 3 /H 2 /CS /G /BPC 2 /F /Fl "
        b"/DP << /Predictor 15 /Columns 3 /Colors 1 /BitsPerComponent 2 >> ID "
        + zlib.compress(b"\x00\x1b\x00\xe4")
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert (
        decode_inline_samples(scan_inline_images(content)[0], max_lzw_clear_codes=1024)
        == b"\xe7\x18"
    )


def test_recolor_inline_lzw_png_predictor(content_pdf: Build) -> None:
    predicted = b"\x00\x00\x40\x00\x80\xff"
    source = content_pdf(
        b"BI /W 2 /H 2 /CS /G /BPC 8 /F /LZW "
        b"/DP << /Predictor 15 /Columns 2 /Colors 1 /BitsPerComponent 8 /EarlyChange 1 >> ID "
        + encode_lzw(predicted, max_clear_codes=1024)
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert (
        decode_inline_samples(scan_inline_images(content)[0], max_lzw_clear_codes=1024)
        == b"\xff\xbf\x7f\x00"
    )


@pytest.mark.parametrize("codec", [b"/Fl", b"/LZW"])
def test_recolor_wrapped_inline_png_predictor(content_pdf: Build, codec: bytes) -> None:
    predicted = b"\x00\x00\x40\x00\x80\xff"
    compressed = (
        zlib.compress(predicted) if codec == b"/Fl" else encode_lzw(predicted, max_clear_codes=1024)
    )
    encoded = compressed.hex().upper().encode() + b">"
    source = content_pdf(
        b"BI /W 2 /H 2 /CS /G /BPC 8 /F [/AHx "
        + codec
        + b"] /DP [null << /Predictor 15 /Columns 2 /Colors 1 /BitsPerComponent 8 >>] "
        + b"ID "
        + encoded
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    assert image.predictor == 15
    assert decode_inline_samples(image, max_lzw_clear_codes=1024) == b"\xff\xbf\x7f\x00"


@pytest.mark.parametrize(
    "parameters",
    [
        b"[<< /Predictor 1 >> null]",
        b"[null << /Predictor 1 >> null]",
    ],
)
def test_inline_parser_rejects_misaligned_lossless_parameters(parameters: bytes) -> None:
    encoded = zlib.compress(b"x").hex().encode() + b">"
    content = (
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl] /DP " + parameters + b" ID " + encoded + b" EI"
    )

    with pytest.raises(ValueError, match="DecodeParms"):
        scan_inline_images(content)


def test_recolor_rejects_unqualified_inline_decode_parameters(content_pdf: Build) -> None:
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl /DP << /Predictor 9 >> ID "
        + zlib.compress(b"x")
        + b" EI"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    ("filter_name", "parameters"),
    [
        (b"/Fl", b"<< /Predictor 1 /Columns 2 /Colors 1 /BitsPerComponent 8 >>"),
        (b"/Fl", b"<< /Predictor 2 /Columns 2 /Colors 1 /BitsPerComponent 8 >>"),
        (b"/Fl", b"<< /Predictor 15 /Columns 2 /Colors 1 /BitsPerComponent 4 >>"),
        (b"/LZW", b"<< /Predictor 1 /EarlyChange 0 >>"),
        (b"/AHx", b"<< /Predictor 1 >>"),
    ],
)
def test_recolor_rejects_unqualified_inline_predictor(
    content_pdf: Build, filter_name: bytes, parameters: bytes
) -> None:
    samples = b"x"
    encoded = (
        zlib.compress(samples)
        if filter_name == b"/Fl"
        else encode_lzw(samples, max_clear_codes=1024)
        if filter_name == b"/LZW"
        else samples.hex().encode() + b">"
    )
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F "
        + filter_name
        + b" /DP "
        + parameters
        + b" ID "
        + encoded
        + b" EI"
    )

    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_flate_inline_data_may_contain_ei(content_pdf: Build) -> None:
    samples = b" EI x "
    encoded = zlib.compress(samples, level=0)
    assert b" EI " in encoded
    source = content_pdf(b"BI /W 6 /H 1 /CS /G /BPC 8 /F /Fl ID " + encoded + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert zlib.decompress(scan_inline_images(content)[0].data) == bytes(
        255 - sample for sample in samples
    )


def test_flate_inline_image_in_form(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID " + zlib.compress(b"x") + b" EI",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = pdf.pages[0].Resources.XObject.Fm.read_bytes()
    assert zlib.decompress(scan_inline_images(content)[0].data) == b"\x87"


@pytest.mark.parametrize("encoded", [b"bad", zlib.compress(b"x")[:-1]])
def test_inline_parser_rejects_malformed_flate(encoded: bytes) -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID " + encoded + b" EI"
    with pytest.raises(ValueError, match="Flate"):
        scan_inline_images(content)
    with pytest.raises(VerificationError, match="Flate"):
        _raw_color_ops(content)


def test_flate_inline_verifier_rejects_wrong_pixels(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID " + zlib.compress(b"x") + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    revision = plan.revisions[0]
    wrong = replace(
        plan,
        revisions=(
            replace(
                revision, patches=(replace(revision.patches[0], replacement=zlib.compress(b"x")),)
            ),
        ),
    )
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    ("outer", "inner", "samples"),
    [
        (b"/AHx", b"/Fl", b"xyz"),
        (b"/A85", b"/FlateDecode", b"xyz"),
        (b"/RL", b"/Fl", b"x"),
    ],
)
def test_recolor_inline_filter_chain(
    content_pdf: Build, outer: bytes, inner: bytes, samples: bytes
) -> None:
    compressed = zlib.compress(samples)
    if outer == b"/AHx":
        encoded = compressed.hex().encode("ascii") + b">"
    elif outer == b"/A85":
        encoded = base64.a85encode(compressed) + b"~>"
    else:
        encoded = bytes((len(compressed) - 1,)) + compressed + b"\x80"
    space = b"/G" if len(samples) == 1 else b"/RGB"
    source = content_pdf(
        b"BI /W 1 /H 1 /CS "
        + space
        + b" /BPC 8 /F ["
        + outer
        + b" "
        + inner
        + b"] ID "
        + encoded
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    if outer == b"/AHx":
        inner_bytes = bytes.fromhex(image.data[:-1].decode("ascii"))
    elif outer == b"/A85":
        inner_bytes = base64.a85decode(image.data[:-2])
    else:
        inner_bytes = image.data[1:-1]
        assert image.data[0] == len(inner_bytes) - 1
    assert zlib.decompress(inner_bytes) == bytes(255 - sample for sample in samples)
    assert b"0.8 g" in content


@pytest.mark.parametrize(
    "filters",
    [
        b"[/Fl /AHx]",
        b"[/Fl /DCT]",
        b"[/AHx /Fl /Fl]",
        b"[/AHx /RL /A85 /AHx /RL /A85 /AHx /RL /Fl]",
    ],
)
def test_inline_parser_rejects_other_filter_chains(filters: bytes) -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 /F " + filters + b" ID x EI"
    with pytest.raises(ValueError, match="filter chain is unsupported"):
        scan_inline_images(content)
    with pytest.raises(VerificationError, match="filter chain is unsupported"):
        _raw_color_ops(content)


def test_inline_chain_rejects_invalid_inner_flate(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl] ID 626164> EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


@pytest.mark.parametrize(
    "names",
    [
        ("ASCIIHexDecode",),
        ("ASCII85Decode",),
        ("RunLengthDecode",),
        ("FlateDecode",),
        ("LZWDecode",),
        ("ASCIIHexDecode", "ASCII85Decode"),
        ("ASCII85Decode", "RunLengthDecode"),
        ("RunLengthDecode", "ASCIIHexDecode", "FlateDecode"),
        ("ASCIIHexDecode", "ASCII85Decode", "RunLengthDecode", "LZWDecode"),
        ("ASCIIHexDecode", "ASCII85Decode", "RunLengthDecode", "ASCIIHexDecode"),
        ("RunLengthDecode", "RunLengthDecode", "ASCIIHexDecode", "FlateDecode"),
        (
            "ASCIIHexDecode",
            "ASCII85Decode",
            "RunLengthDecode",
            "ASCIIHexDecode",
            "ASCII85Decode",
            "RunLengthDecode",
            "ASCIIHexDecode",
            "FlateDecode",
        ),
    ],
)
def test_recolor_inline_filter_array(content_pdf: Build, names: tuple[str, ...]) -> None:
    source_samples = b"x"
    encoded = _encode(source_samples, names)
    filters = b"[" + b" ".join(b"/" + name.encode("ascii") for name in names) + b"]"
    source = content_pdf(
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F " + filters + b" ID " + encoded + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    decoded = image.data
    for name in names:
        if name == "ASCIIHexDecode":
            decoded = bytes.fromhex(decoded[:-1].decode("ascii"))
        elif name == "ASCII85Decode":
            decoded = base64.a85decode(decoded[:-2])
        elif name == "RunLengthDecode":
            assert decoded[0] == len(decoded) - 3
            decoded = decoded[1:-1]
        elif name == "LZWDecode":
            decoded = LzwCodec().decode(decoded)
        else:
            decoded = zlib.decompress(decoded)
    assert decoded == bytes((255 - source_samples[0],))
    assert b"0.8 g" in content


def test_inline_multi_filter_chain_rejects_invalid_inner_data(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /A85 /Fl] ID 78797A> EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_long_inline_chain_rejects_encoded_expansion() -> None:
    with pytest.raises(ValueError, match="encoded data exceeds"):
        _encode_samples(b"x" * 17_000, ("/AHx",) * 8, 1_024)


@pytest.mark.parametrize(
    ("outer", "name", "samples"),
    [
        (None, b"/LZW", b"x"),
        (None, b"/LZWDecode", b"xyz"),
        (b"/AHx", b"/LZW", b"xyz"),
        (b"/A85", b"/LZWDecode", b"xyz"),
        (b"/RL", b"/LZW", b"x"),
    ],
)
def test_recolor_inline_lzw(
    content_pdf: Build, outer: bytes | None, name: bytes, samples: bytes
) -> None:
    compressed = LzwCodec().encode(samples)
    if outer == b"/AHx":
        encoded = compressed.hex().encode("ascii") + b">"
    elif outer == b"/A85":
        encoded = base64.a85encode(compressed) + b"~>"
    elif outer == b"/RL":
        encoded = bytes((len(compressed) - 1,)) + compressed + b"\x80"
    else:
        encoded = compressed
    filters = name if outer is None else b"[" + outer + b" " + name + b"]"
    space = b"/G" if len(samples) == 1 else b"/RGB"
    source = content_pdf(
        b"BI /W 1 /H 1 /CS "
        + space
        + b" /BPC 8 /F "
        + filters
        + b" ID "
        + encoded
        + b" EI 0.2 g 0 0 1 1 re f"
    )
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    image = scan_inline_images(content)[0]
    if outer == b"/AHx":
        compressed = bytes.fromhex(image.data[:-1].decode("ascii"))
    elif outer == b"/A85":
        compressed = base64.a85decode(image.data[:-2])
    elif outer == b"/RL":
        compressed = image.data[1:-1]
        assert image.data[0] == len(compressed) - 1
    else:
        compressed = image.data
    assert LzwCodec().decode(compressed) == bytes(255 - sample for sample in samples)
    assert b"0.8 g" in content


@pytest.mark.parametrize("encoded", [b"bad", b"\x80\x1e\x20", b"\x80\x1e\x20\x21", b"\x80\x80"])
def test_inline_lzw_rejects_malformed_stream(content_pdf: Build, encoded: bytes) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /LZW ID " + encoded + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert plan.rejected


def test_inline_lzw_verifier_rejects_wrong_pixels(content_pdf: Build) -> None:
    original = LzwCodec().encode(b"x")
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /LZW ID " + original + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    wrong = replace(
        plan,
        revisions=(
            replace(
                plan.revisions[0],
                patches=(replace(plan.revisions[0].patches[0], replacement=original),),
            ),
        ),
    )
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


def test_run_length_flate_chain_keeps_ei_inside_payload(content_pdf: Build) -> None:
    samples = b" EI x "
    compressed = zlib.compress(samples, level=0)
    assert b" EI " in compressed
    encoded = bytes((len(compressed) - 1,)) + compressed + b"\x80"
    source = content_pdf(b"BI /W 6 /H 1 /CS /G /BPC 8 /F [/RL /Fl] ID " + encoded + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = scan_inline_images(pdf.pages[0].Contents[0].read_bytes())[0]
    assert zlib.decompress(image.data[1:-1]) == bytes(255 - sample for sample in samples)


def test_skip_preserves_filtered_inline_image(content_pdf: Build) -> None:
    inline = b"BI /W 1 /H 1 /CS /G /BPC 8 /Filter /ASCIIHexDecode ID 78> EI"
    source = content_pdf(inline + b" 0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_skipped == 1
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[0].Contents)
    assert inline in content
    assert b"0.8 g" in content


@pytest.mark.parametrize(
    ("filter_name", "encoded"),
    [
        (b"/CCF", b"00>"),
        (b"/JBIG2Decode", b"00>"),
    ],
)
def test_wrapped_bilevel_inline_data_is_preserved_only_in_skip_mode(
    content_pdf: Build, filter_name: bytes, encoded: bytes
) -> None:
    inline = b"BI /W 1 /H 1 /CS /G /BPC 1 /F [/AHx " + filter_name + b"] ID " + encoded + b" EI"
    source = content_pdf(inline + b" 0.2 g 0 0 1 1 re f")

    skipped = plan_bytes(source, Invert(canvas="preserve"))
    recolored = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not skipped.rejected, skipped.blockers
    assert skipped.counts.images_skipped == 1
    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {item.code for item in recolored.blockers}
    candidate = append_content_batch_revision(source, skipped.input_sha256, skipped.revisions)
    verify_transform(source, candidate, skipped)


@pytest.mark.parametrize(
    "encoded",
    [b"7G>", b">", b"7878>", b"78FF>"],
)
def test_recolor_rejects_invalid_filtered_inline_samples(
    content_pdf: Build, encoded: bytes
) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID " + encoded + b" EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_inline_image_in_form_recolors_each_use_once(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI 0.2 g 0 0 1 1 re f",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do /Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    assert plan.counts.images_recolored == 2
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = pdf.pages[0].Resources.XObject.Fm.read_bytes()
    assert b"ID \x87 EI" in content
    assert b"0.8 g" in content


def test_inline_form_verifier_rejects_wrong_pixels(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected, plan.blockers
    revision = plan.revisions[0]
    wrong = replace(
        plan,
        revisions=(
            replace(revision, patches=(replace(revision.patches[0], replacement=b"\x00"),)),
        ),
    )
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


def test_inline_form_default_gray_blocks_recolor(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(
            b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 1, 1]),
            Resources=pikepdf.Dictionary(
                ColorSpace=pikepdf.Dictionary(DefaultGray=pikepdf.Name.DeviceGray)
            ),
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_inline_image_with_output_intent_stays_blocked(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    with pikepdf.open(BytesIO(source)) as pdf:
        pdf.Root.OutputIntents = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.GTS_PDFX)])
        output = BytesIO()
        pdf.save(output)
    plan = plan_bytes(
        output.getvalue(), Invert(canvas="preserve"), TransformPolicy(images="recolor")
    )

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}


def test_inline_verifier_rejects_wrong_pixels(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    revision = plan.revisions[0]
    wrong = replace(
        plan,
        revisions=(
            replace(revision, patches=(replace(revision.patches[0], replacement=b"\x00"),)),
        ),
    )
    candidate = append_content_batch_revision(source, wrong.input_sha256, wrong.revisions)

    with pytest.raises(VerificationError, match="inline image pixels differ"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"BI /W 1 /H 1 /CS /G /BPC 8", "no ID"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 IDx", "ID separator"),
        (b"BI /W 1 /W 1 /H 1 /CS /G /BPC 8 ID x EI", "parameters are invalid"),
        (b"BI /W 1 /H 1 /CS /G /BPC 3 ID x EI", "parameters are unsupported"),
        (b"BI /W 1 /H 1 /CS /DeviceN /BPC 8 ID x EI", "color space is unsupported"),
        (b"BI /W 1 /H 1 /CS /CMYK /BPC 4 ID ab EI", "packed color space is unsupported"),
        (b"BI /W 2 /H 1 /CS /G /BPC 8 ID x", "data length differs"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EZ", "no EI"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EIfoo", "not delimited"),
    ],
)
def test_inline_pixel_parser_rejects_ambiguous_data(content: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        scan_inline_images(content)


def test_inline_pixel_parser_ignores_comments_and_literal_bi() -> None:
    content = b"(BI fake) % comment\nBI /W 1 % width\n/H 1 /CS /G /BPC 8 ID x EI"
    images = scan_inline_images(content)

    assert len(images) == 1
    assert images[0].data == b"x"
    assert images[0].header.startswith(b"BI /W 1")
    assert images[0].trailer == b" EI"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID 78 EI", "filter end marker"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 /F /A85 ID F) EI", "filter end marker"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID \x02x", "filter end marker"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 /F /JPX ID x EI", "filter is unsupported"),
        (b"BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /Filter /AHx ID 78> EI", "unsupported"),
        (b"BI /W 4194305 /H 1 /CS /G /BPC 8 ID x EI", "sample count exceeds"),
    ],
)
def test_inline_pixel_parser_rejects_invalid_filter_envelopes(content: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        scan_inline_images(content)


def test_skip_rejects_inline_image_with_nonterminating_filter(content_pdf: Build) -> None:
    source = content_pdf(b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID x EI")

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert [blocker.code for blocker in plan.blockers] == [RejectionCode.UNSUPPORTED_INLINE_IMAGE]
    assert plan.revisions == ()


@pytest.mark.parametrize(
    "content",
    [
        b"BI /W 1 /H 1 /CS /G /BPC 8",
        b"BI /W 1 /H 1 /CS /G /BPC 8 ID",
        b"BI /W 1 /W 2 /H 1 /CS /G /BPC 8 ID x EI",
        b"BI /W 0 /H 1 /CS /G /BPC 8 ID x EI",
        b"BI /W 1 /H 1 /CS /G /BPC 3 ID x EI",
        b"BI /W 1 /H 1 /CS /CMYK /BPC 8 ID x EI",
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID x EI",
        b"BI /W 2 /H 1 /CS /G /BPC 8 ID x EI",
        b"BI /W 1 /H 1 /CS /G /BPC 8 ID xE I",
        b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EX",
        b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EIfoo",
    ],
)
def test_independent_verifier_rejects_ambiguous_inline_image(content: bytes) -> None:
    with pytest.raises(VerificationError):
        _raw_color_ops(content)


@pytest.mark.parametrize(
    "content",
    [
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID 78 EI",
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /A85 ID F) EI",
        b"BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID \x02x",
    ],
)
def test_independent_verifier_rejects_unterminated_inline_filter(content: bytes) -> None:
    with pytest.raises(VerificationError):
        _raw_color_ops(content)


@pytest.mark.parametrize(
    ("gray", "decode", "sample", "expected"),
    [
        (True, [0, 1], b"\x20", b"\x00"),
        (True, [1, 0], b"\x20", b"\xff"),
        (False, [0, 1, 0, 1, 0, 1], b"\x0a\x14\x1e", b"\xff\x00\x00"),
        (False, [1, 0, 0, 1, 1, 0], b"\x0a\x14\x1e", b"\x00\x00\xff"),
    ],
)
def test_explicit_image_decode_mapping_recolors_and_verifies(
    content_pdf: Build,
    gray: bool,
    decode: list[int],
    sample: bytes,
    expected: bytes,
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, sample, gray=gray)
        image.Decode = pikepdf.Array(decode)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    target = (0, 0, 0) if gray else (255, 0, 0)
    plan = plan_bytes(source, SetColor(target), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert list(image.Decode) == decode


def test_indexed_image_accepts_explicit_default_decode(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b"\x00\xff")]
        )
        image.Decode = pikepdf.Array([0, 255])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\x01"


def test_reversed_gray_decode_matches_replace_by_displayed_color(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.Decode = pikepdf.Array([1, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(
        source,
        Replace((255, 255, 255), (0, 0, 0)),
        TransformPolicy(images="recolor"),
    )
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == b"\xff"


@pytest.mark.parametrize("decode", [[0], [0, 2], [0.1, 1], [True, 1], ["bad", 1]])
def test_recolor_rejects_unqualified_decode_mapping(
    content_pdf: Build, decode: list[object]
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x20", gray=True)
        image.Decode = pikepdf.Array(decode)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_shared_image_is_recolored_once_for_both_pages(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x00", gray=True)))

    source = content_pdf(pages=((b"/Im Do",), (b"/Im Do",)), resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    assert plan.counts.images_recolored == 1
    assert plan.affected_pages == (0, 1)


def test_page_selection_rejects_shared_image_recolor(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x00", gray=True)))

    source = content_pdf(pages=((b"/Im Do",), (b"/Im Do",)), resources=resources)
    plan = plan_bytes(
        source, Invert(canvas="preserve"), TransformPolicy(images="recolor", pages=(0,))
    )

    assert plan.rejected
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in [item.code for item in plan.blockers]
    assert plan.object_revisions == ()
    partial = plan_bytes(
        source,
        Invert(canvas="preserve"),
        TransformPolicy(images="recolor", pages=(0,), allow_partial=True),
    )
    assert partial.rejected
    assert not partial.partial


def test_partial_mode_rejects_image_shared_with_skipped_page(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=_image(pdf, b"\x00", gray=True)))

    source = content_pdf(
        pages=((b"/Im Do",), (b"/Im Do 0 0 0 1 k 0 0 1 1 re f",)),
        resources=resources,
    )
    plan = plan_bytes(
        source,
        Invert(canvas="preserve"),
        TransformPolicy(images="recolor", allow_partial=True),
    )

    assert plan.rejected
    assert not plan.partial
    assert plan.requested_pages == (0, 1)
    assert plan.skipped_pages == (1,)
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in [item.code for item in plan.blockers]


def test_page_selection_recolors_only_image_on_selected_page(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(pages=((b"",), (b"",)))))
    for page in pdf.pages:
        image = _image(pdf, b"\x00", gray=True)
        page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
        page.obj.Contents = pdf.make_stream(b"/Im Do")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(
        source, Invert(canvas="preserve"), TransformPolicy(images="recolor", pages=(0,))
    )

    assert not plan.rejected, plan.blockers
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, replace(plan, selected_pages=(1,)))
    with pikepdf.open(BytesIO(candidate)) as updated:
        assert updated.pages[0].Resources.XObject.Im.read_bytes() == b"\xff"
        assert updated.pages[1].Resources.XObject.Im.read_bytes() == b"\x00"


def test_page_selection_clones_form_with_inline_image(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(pages=((b"",), (b"",)))))
    form = pdf.make_stream(
        b"BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 00> EI",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 1, 1]),
        Resources=pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceGray)),
    )
    for page in pdf.pages:
        page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))
        page.obj.Contents = pdf.make_stream(b"/Fm Do")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()

    plan = plan_bytes(
        source, Invert(canvas="preserve"), TransformPolicy(images="recolor", pages=(0,))
    )

    assert not plan.rejected, plan.blockers
    assert plan.affected_pages == (0,)
    candidate = append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        object_revisions=plan.object_revisions,
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as updated:
        first = updated.pages[0].Resources.XObject.Fm.read_bytes()
        second = updated.pages[1].Resources.XObject.Fm.read_bytes()
        assert scan_inline_images(first)[0].data == b"FF>"
        assert scan_inline_images(second)[0].data == b"00>"


def test_page_selection_preserves_inline_image_on_unselected_page(content_pdf: Build) -> None:
    source = content_pdf(
        pages=(
            (b"0.2 g 0 0 1 1 re f",),
            (b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI",),
        )
    )
    plan = plan_bytes(
        source, Invert(canvas="preserve"), TransformPolicy(images="recolor", pages=(0,))
    )

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(source, plan.input_sha256, plan.revisions)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        content = b"".join(stream.read_bytes() for stream in pdf.pages[1].Contents)
        assert scan_inline_images(content)[0].data == b"x"


@pytest.mark.parametrize(
    ("palette", "samples", "expected"),
    [
        (b"\x00\xff", b"\x00\x01", b"\x01\x00"),
        (b"\x00\x00\x00\xff\xff\xff", b"\x01\x00", b"\x00\x01"),
    ],
)
def test_indexed_image_remaps_samples_to_existing_palette_colors(
    content_pdf: Build, palette: bytes, samples: bytes, expected: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, samples, gray=True)
        image.Width = len(samples)
        image.ColorSpace = pikepdf.Array(
            [
                pikepdf.Name.Indexed,
                pikepdf.Name.DeviceGray if len(palette) == 2 else pikepdf.Name.DeviceRGB,
                1,
                pikepdf.String(palette),
            ]
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert pdf.pages[0].Resources.XObject.Im.read_bytes() == expected


@pytest.mark.parametrize("samples", [b"\x01", b"\x02"])
def test_indexed_image_rejects_missing_target_or_invalid_index(
    content_pdf: Build, samples: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, samples, gray=True)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b"\x00\x80")]
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_indexed_image_contract_rejects_wrong_indices(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b"\x00\xff")]
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    wrong = replace(plan, object_revisions=(replace(plan.object_revisions[0], decoded=b"\x00"),))
    candidate = append_content_batch_revision(
        source, wrong.input_sha256, wrong.revisions, object_revisions=wrong.object_revisions
    )
    with pytest.raises(VerificationError, match="image pixels"):
        verify_transform(source, candidate, wrong)


@pytest.mark.parametrize(
    ("base", "hival", "lookup"),
    [
        ("DeviceCMYK", 1, b"\x00" * 8),
        ("DeviceGray", 1.5, b"\x00\xff"),
        ("DeviceGray", True, b"\x00\xff"),
        ("DeviceGray", 256, b"\x00" * 257),
        ("DeviceGray", 1, 7),
        ("DeviceGray", 1, b"\x00"),
    ],
)
def test_indexed_image_rejects_invalid_palette(
    content_pdf: Build, base: str, hival: object, lookup: bytes | int
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.ColorSpace = pikepdf.Array(
            [
                pikepdf.Name.Indexed,
                pikepdf.Name("/" + base),
                hival,
                pikepdf.String(lookup) if isinstance(lookup, bytes) else lookup,
            ]
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_indexed_image_rejects_indirect_lookup(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        lookup = pdf.make_indirect(pikepdf.String(b"\x00\xff"))
        image.ColorSpace = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, lookup])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize(
    "case",
    [
        (8, 2, b"\x00\x01", b"\x01\x00", b"\x00\xff", False),
        (1, 3, b"\x5f", b"\xbf", b"\x00\xff", True),
        (
            2,
            3,
            b"\x1b",
            b"\xe7",
            b"\x00" * 3 + b"\x55" * 3 + b"\xaa" * 3 + b"\xff" * 3,
            True,
        ),
    ],
)
def test_indexed_image_recolors_with_unchanged_lookup_stream(
    content_pdf: Build, case: tuple[int, int, bytes, bytes, bytes, bool]
) -> None:
    bits, width, source_bytes, expected, lookup_bytes, compressed = case

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _packed_image(pdf, source_bytes, bits, width)
        lookup = pdf.make_stream(lookup_bytes)
        if compressed:
            lookup.write(zlib.compress(lookup_bytes), filter=pikepdf.Name.FlateDecode)
        base = pikepdf.Name.DeviceRGB if len(lookup_bytes) > 4 else pikepdf.Name.DeviceGray
        hival = (1 << bits) - 1 if bits != 8 else 1
        image.ColorSpace = pikepdf.Array([pikepdf.Name.Indexed, base, hival, lookup])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == expected
        assert image.ColorSpace[3].read_bytes() == lookup_bytes


def test_indexed_image_rejects_lookup_stream_with_wrong_length(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        lookup = pdf.make_stream(b"\x00")
        image.ColorSpace = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, lookup])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_indexed_image_verifier_rejects_modified_lookup_stream(content_pdf: Build) -> None:
    lookup_bytes = b"\x00\xff"

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        lookup = pdf.make_stream(lookup_bytes)
        image.ColorSpace = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, lookup])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    with pikepdf.open(BytesIO(source)) as pdf:
        lookup_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.ColorSpace[3].objgen)
    altered = ObjectRevision(lookup_ref, (), hashlib.sha256(lookup_bytes).hexdigest(), b"\x00\x80")
    candidate = append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        object_revisions=(*plan.object_revisions, altered),
    )
    with pytest.raises(VerificationError):
        verify_transform(source, candidate, plan)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("Width", 0),
        ("Height", 0),
        ("Width", 1.5),
        ("Height", 1.5),
        ("Width", True),
        ("Height", True),
        ("BitsPerComponent", 3),
        ("Decode", pikepdf.Array([0, 1])),
        ("Width", 2),
    ],
)
def test_recolor_rejects_invalid_image_sample_shape(
    content_pdf: Build, key: str, value: object
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.ColorSpace = pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b"\x00\xff")]
        )
        image["/" + key] = value
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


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


@pytest.mark.parametrize("gray", [False, True])
def test_recolor_preserves_color_key_transparency(content_pdf: Build, gray: bool) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        samples = b"\x78\x00\x00\x0a\x00\x00" if not gray else b"\x78\x0a"
        image = _image(pdf, samples, gray=gray)
        image.Width = 2
        image.Mask = pikepdf.Array([100, 155] if gray else [100, 155, 0, 255, 0, 255])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == (b"\x87\xff\xff\xf5\xff\xff" if not gray else b"\x87\xf5")
        assert list(image.Mask) == ([100, 155] if gray else [100, 155, 0, 255, 0, 255])


@pytest.mark.parametrize("sample", [b"\x00", b"\xff"])
def test_set_color_rejects_color_key_transparency_change(content_pdf: Build, sample: bytes) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, sample, gray=True)
        image.Mask = pikepdf.Array([0, 0])
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    target = (255, 255, 255) if sample == b"\x00" else (0, 0, 0)
    plan = plan_bytes(source, SetColor(target), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    assert "transparency would change" in plan.blockers[0].message


@pytest.mark.parametrize("mask", [[0], [0, 1.5], [False, 0], [155, 100], [0, 256]])
def test_recolor_rejects_invalid_color_key_ranges(content_pdf: Build, mask: list[object]) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x78", gray=True)
        image.Mask = pikepdf.Array(mask)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize("image_mask", [False, True])
def test_recolor_rejects_image_mask_or_conflicting_masks(
    content_pdf: Build, image_mask: bool
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x78", gray=True)
        mask = _image(pdf, b"\x40", gray=True)
        if image_mask:
            image.Mask = mask
        else:
            image.Mask = pikepdf.Array([100, 155])
            image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_recolor_preserves_explicit_image_mask(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pdf.make_stream(
            b"\xa0",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=3,
            Height=1,
            ImageMask=True,
        )
        image = _image(pdf, bytes((10, 20, 30)) * 3)
        image.Width = 3
        image.Mask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == bytes((245, 235, 225)) * 3
        assert image.Mask.read_bytes() == b"\xa0"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ImageMask", False),
        ("ImageMask", pikepdf.Name.Image),
        ("Subtype", pikepdf.Name.Form),
        ("BitsPerComponent", 1),
        ("ColorSpace", pikepdf.Name.DeviceGray),
        ("Width", 2),
        ("Height", 2),
        ("Decode", pikepdf.Array([0, 0])),
        ("Filter", pikepdf.Name.DCTDecode),
        ("Mask", pikepdf.Array([0, 1])),
        ("SMask", pikepdf.Array([0, 1])),
        ("Matte", pikepdf.Array([0])),
        ("SMaskInData", 1),
        ("Alternates", pikepdf.Array([])),
        ("OPI", pikepdf.Dictionary()),
    ],
)
def test_recolor_rejects_unqualified_explicit_image_mask(
    content_pdf: Build, field: str, value: object
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pdf.make_stream(
            b"\xa0",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=3,
            Height=1,
            ImageMask=True,
        )
        mask["/" + field] = value
        image = _image(pdf, bytes((10, 20, 30)) * 3)
        image.Width = 3
        image.Mask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)
    with pytest.raises(VerificationError):
        _image_explicit_mask(image)


def test_recolor_rejects_explicit_mask_with_wrong_sample_count(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pdf.make_stream(
            b"\xa0\x00",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=3,
            Height=1,
            ImageMask=True,
        )
        image = _image(pdf, bytes((10, 20, 30)) * 3)
        image.Width = 3
        image.Mask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    assert "explicit mask sample count" in plan.blockers[0].message


@pytest.mark.parametrize("kind", ["direct", "nonstream", "conflicting"])
def test_recolor_rejects_invalid_explicit_mask_reference(content_pdf: Build, kind: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, bytes((10, 20, 30)))
        if kind == "direct":
            image.Mask = pikepdf.Dictionary(ImageMask=True)
        elif kind == "nonstream":
            image.Mask = pdf.make_indirect(pikepdf.Dictionary(ImageMask=True))
        else:
            image.Mask = pdf.make_stream(
                b"\x80",
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Image,
                Width=1,
                Height=1,
                ImageMask=True,
            )
            image.SMask = _image(pdf, b"\x80", gray=True)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)
    with pytest.raises(VerificationError):
        _image_explicit_mask(image)


@pytest.mark.parametrize("decode", [None, [0, 1], [1, 0]])
def test_recolor_preserves_soft_mask_pixels(content_pdf: Build, decode: list[int] | None) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x40", gray=True)
        if decode is not None:
            mask.Decode = pikepdf.Array(decode)
        image = _image(pdf, b"\x0a\x14\x1e")
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == b"\xf5\xeb\xe1"
        assert image.SMask.read_bytes() == b"\x40"
        if decode is not None:
            assert list(image.SMask.Decode) == decode


@pytest.mark.parametrize("gray", [False, True])
@pytest.mark.parametrize(
    ("bits", "alpha"),
    [
        (1, b"\x80"),
        (1, b"\xff"),
        (2, b"\xc0"),
        (2, b"\xff"),
        (4, b"\xf0"),
        (4, b"\xff"),
        (8, b"\xff"),
        (16, b"\xff\xff"),
    ],
)
def test_recolor_accepts_opaque_soft_mask_with_matte(
    content_pdf: Build, gray: bool, bits: int, alpha: bytes
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, alpha, gray=True)
        mask.BitsPerComponent = bits
        mask.Matte = pikepdf.Array([0.9] if gray else [0.9, 0.2, 0.1])
        image = _image(pdf, b"\x0a" if gray else b"\x0a\x14\x1e", gray=gray)
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == (b"\xf5" if gray else b"\xf5\xeb\xe1")
        assert image.SMask.read_bytes() == alpha
        assert tuple(str(value) for value in image.SMask.Matte) == (
            ("0.9",) if gray else ("0.9", "0.2", "0.1")
        )


@pytest.mark.parametrize("case", ["partial", "reversed", "shape", "depth"])
def test_recolor_rejects_unqualified_soft_mask_matte(content_pdf: Build, case: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x80" if case == "partial" else b"\xff", gray=True)
        mask.Matte = pikepdf.Array([0.9, 0.2, 0.1])
        if case == "reversed":
            mask.Decode = pikepdf.Array([1, 0])
        elif case == "shape":
            mask.Matte = pikepdf.Array([0.9, 0.2])
        elif case == "depth":
            mask.BitsPerComponent = 4
            mask.write(b"\xe0")
        image = _image(pdf, b"\x0a\x14\x1e")
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM in {blocker.code for blocker in plan.blockers}
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)
    if case in ("partial", "depth"):
        with pikepdf.open(BytesIO(source)) as pdf:
            image_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.objgen)
            mask_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.SMask.objgen)
        decoder = IndependentContentDecoder(source, inspect_bytes(source))
        with pytest.raises(VerificationError, match="Matte requires full opacity"):
            _check_image_mask_pixels((decoder, decoder), image_ref, mask_ref, 1)
    else:
        with pytest.raises(VerificationError, match="Matte is unqualified"):
            _image_soft_mask(image)


@pytest.mark.parametrize(
    ("bits", "alpha"),
    [
        (1, b"\xa0\x60"),
        (2, b"\x1b\xe4"),
        (4, b"\x12\x30\x45\x60"),
        (16, b"\x00\x00\x40\x00\x80\x00\xff\xff\x20\x00\xc0\x00"),
    ],
)
def test_recolor_preserves_soft_mask_sample_depth(
    content_pdf: Build, bits: int, alpha: bytes
) -> None:
    samples = bytes((10, 20, 30)) * 6

    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _packed_image(pdf, alpha, bits, 3, 2)
        image = _image(pdf, samples)
        image.Width = 3
        image.Height = 2
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))

    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == bytes((245, 235, 225)) * 6
        assert image.SMask.read_bytes() == alpha


def test_recolor_preserves_predicted_soft_mask_pixels(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x40\x80", gray=True)
        mask.Width = 2
        mask.write(zlib.compress(b"\x40\x40"), filter=pikepdf.Name.FlateDecode)
        mask.DecodeParms = pikepdf.Dictionary(Predictor=2, Columns=2)
        image = _image(pdf, b"\x00\xff", gray=True)
        image.Width = 2
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        image = pdf.pages[0].Resources.XObject.Im
        assert image.read_bytes() == b"\xff\x00"
        assert image.SMask.read_bytes() == b"\x40\x80"


@pytest.mark.parametrize("packed", [False, True])
def test_recolor_verifier_rejects_changed_soft_mask_pixels(
    content_pdf: Build, packed: bool
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x40", gray=True)
        image = _packed_image(pdf, b"\x00", 1, 1) if packed else _image(pdf, b"\x00", gray=True)
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    with pikepdf.open(BytesIO(source)) as pdf:
        mask_ref = ObjectRef(*pdf.pages[0].Resources.XObject.Im.SMask.objgen)
    changed_mask = ObjectRevision(mask_ref, (), hashlib.sha256(b"\x40").hexdigest(), b"\x80")
    candidate = append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        object_revisions=(*plan.object_revisions, changed_mask),
    )
    with pytest.raises(VerificationError, match="stream bytes changed"):
        verify_transform(source, candidate, plan)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BitsPerComponent", 12),
        ("ColorSpace", pikepdf.Name.DeviceRGB),
        ("Width", 2),
        ("Height", 2),
        ("Subtype", pikepdf.Name.Form),
        ("ImageMask", True),
        ("Decode", pikepdf.Array([0, 1, 0, 1])),
        ("Decode", pikepdf.Array([0, 0.5])),
        ("Decode", pikepdf.Array([True, False])),
        ("Matte", pikepdf.Array([0])),
        ("SMaskInData", 1),
    ],
)
def test_recolor_rejects_unqualified_soft_mask(content_pdf: Build, key: str, value: object) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x40", gray=True)
        image = _image(pdf, b"\x0a\x14\x1e")
        mask["/" + key] = value
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    assert "soft mask" in plan.blockers[0].message
    reader = PdfReader(BytesIO(source))
    page_resources = reader.pages[0]["/Resources"]
    assert isinstance(page_resources, DictionaryObject)
    xobjects = page_resources["/XObject"]
    assert isinstance(xobjects, DictionaryObject)
    image = xobjects["/Im"]
    assert isinstance(image, StreamObject)
    with pytest.raises(VerificationError):
        _image_soft_mask(image)


@pytest.mark.parametrize("codec", [False, True])
def test_recolor_rejects_soft_mask_codec_or_sample_count(content_pdf: Build, codec: bool) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = _image(pdf, b"\x40", gray=True)
        image = _image(pdf, b"\x0a\x14\x1e")
        if codec:
            mask.write(b"invalid", filter=pikepdf.Name.DCTDecode)
        else:
            mask.write(zlib.compress(b"\x40\x80"), filter=pikepdf.Name.FlateDecode)
        image.SMask = mask
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    assert ("image filter chain" if codec else "soft mask") in plan.blockers[0].message


@pytest.mark.parametrize("indirect", [False, True])
def test_recolor_rejects_soft_mask_without_image_stream(content_pdf: Build, indirect: bool) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.SMask = (
            pdf.make_indirect(pikepdf.Dictionary(Subtype=pikepdf.Name.Image))
            if indirect
            else pikepdf.Name.None_
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]
    assert "soft mask" in plan.blockers[0].message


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


@pytest.mark.parametrize(
    ("filters", "parameters"),
    [
        (("FlateDecode", "ASCII85Decode"), None),
        (("FlateDecode",), pikepdf.Dictionary(Predictor=9)),
        (("LZWDecode",), pikepdf.Dictionary(EarlyChange=0)),
        (("ASCIIHexDecode",), pikepdf.Dictionary(Predictor=1)),
    ],
)
def test_recolor_rejects_unqualified_filter_chain_or_parameters(
    content_pdf: Build, filters: tuple[str, ...], parameters: pikepdf.Dictionary | None
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x0a", gray=True)
        filter_value = (
            pikepdf.Name("/" + filters[0])
            if len(filters) == 1
            else pikepdf.Array([pikepdf.Name("/" + item) for item in filters])
        )
        image.write(b"invalid", filter=filter_value)
        if parameters is not None:
            image.DecodeParms = parameters
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


@pytest.mark.parametrize("kind", ["scalar", "unknown_key", "chain_mismatch", "plain_parameters"])
def test_recolor_rejects_invalid_filter_parameter_shapes(content_pdf: Build, kind: str) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        if kind == "scalar":
            image.DecodeParms = 1
        elif kind == "unknown_key":
            image.DecodeParms = pikepdf.Dictionary(Rows=1)
        elif kind == "chain_mismatch":
            image.write(
                _encode(b"\x00", ("ASCII85Decode", "FlateDecode")),
                filter=pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]),
            )
            image.DecodeParms = pikepdf.Array([pikepdf.Dictionary()])
        else:
            image.write(_encode(b"\x00", ("ASCIIHexDecode",)), filter=pikepdf.Name.ASCIIHexDecode)
            image.DecodeParms = pikepdf.Dictionary(Predictor=1)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert [blocker.code for blocker in plan.blockers] == [
        RejectionCode.UNSUPPORTED_IMAGE_TRANSFORM
    ]


def test_recolor_accepts_explicit_default_filter_parameters(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = _image(pdf, b"\x00", gray=True)
        image.DecodeParms = pikepdf.Dictionary(Predictor=1)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    source = content_pdf(b"/Im Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not plan.rejected
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, object_revisions=plan.object_revisions
    )
    verify_transform(source, candidate, plan)


def test_image_policy_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError, match="image policy"):
        TransformPolicy(images=cast(Any, "pixels"))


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
