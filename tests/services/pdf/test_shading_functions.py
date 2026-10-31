from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, PdfObject, StreamObject

from nvert.services.pdf import Invert, SetColor, TransformPlan, plan_bytes, verify_transform
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import RejectionCode, VerificationError
from nvert.services.pdf.functions import parse_function
from nvert.services.pdf.shadings import _number_array
from nvert.services.pdf.types import ObjectRef, ObjectRevision
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _source(content_pdf: Build, function_type: int) -> bytes:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function: pikepdf.Dictionary | pikepdf.Stream
        if function_type == 0:
            function = pdf.make_stream(bytes([51, 102, 153, 204, 153, 102]))
            function.FunctionType = 0
            function.Domain = pikepdf.Array([0, 1])
            function.Range = pikepdf.Array([0, 1, 0, 1, 0, 1])
            function.Size = pikepdf.Array([2])
            function.BitsPerSample = 8
        elif function_type == 2:
            function = pdf.make_indirect(
                pikepdf.Dictionary(
                    FunctionType=2,
                    Domain=[0, 1],
                    C0=[0.2, 0.4, 0.6],
                    C1=[0.8, 0.6, 0.4],
                    N=1,
                )
            )
        elif function_type == 3:
            children = []
            for level in (0.2, 0.5, 0.8):
                child = pdf.make_indirect(
                    pikepdf.Dictionary(
                        FunctionType=2,
                        Domain=[0, 1],
                        C0=[level, level, level],
                        C1=[level, level, level],
                        N=1,
                    )
                )
                children.append(child)
            function = pdf.make_indirect(
                pikepdf.Dictionary(
                    FunctionType=3,
                    Domain=[0, 1],
                    Range=[0, 1, 0, 1, 0, 1],
                    Functions=children,
                    Bounds=[0.1, 0.2],
                    Encode=[0, 1, 0, 1, 0, 1],
                )
            )
        elif function_type == 4:
            function = pdf.make_stream(b"{ dup dup }")
            function.FunctionType = 4
            function.Domain = pikepdf.Array([0, 1])
            function.Range = pikepdf.Array([0, 1, 0, 1, 0, 1])
        else:
            raise AssertionError(function_type)
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    return content_pdf(b"/S0 sh", resources=resources)


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
        object_revisions=plan.object_revisions,
    )


@pytest.mark.parametrize("function_type", [0, 2, 3, 4])
def test_affine_function_rewrites_verify(content_pdf: Build, function_type: int) -> None:
    source = _source(content_pdf, function_type)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize(
    ("function_type", "position", "expected"),
    [
        (0, 0.25, (0.65, 0.55, 0.45)),
        (2, 0.25, (0.65, 0.55, 0.45)),
        (3, 0.05, (0.8, 0.8, 0.8)),
        (4, 0.25, (0.75, 0.75, 0.75)),
    ],
)
def test_shading_function_has_independent_expected_color(
    content_pdf: Build, function_type: int, position: float, expected: tuple[float, float, float]
) -> None:
    source = _source(content_pdf, function_type)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    reader = PdfReader(BytesIO(_candidate(source, plan)))
    resources = resolved_get(reader.pages[0], "/Resources")
    assert isinstance(resources, DictionaryObject)
    shadings = resolved_get(resources, "/Shading")
    assert isinstance(shadings, DictionaryObject)
    shading = resolved_get(shadings, "/S0")
    assert isinstance(shading, DictionaryObject)
    function = resolved_get(shading, "/Function")
    assert isinstance(function, PdfObject)
    actual = parse_function(function, lambda stream: stream.get_data())((position,))
    assert actual == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("function_type", [0, 2, 3, 4])
def test_affine_rewrite_has_independent_object_oracle(
    content_pdf: Build, function_type: int
) -> None:
    source = _source(content_pdf, function_type)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    reader = PdfReader(BytesIO(_candidate(source, plan)))
    resources = resolved_get(reader.pages[0], "/Resources")
    assert isinstance(resources, DictionaryObject)
    shadings = resolved_get(resources, "/Shading")
    assert isinstance(shadings, DictionaryObject)
    shading = resolved_get(shadings, "/S0")
    assert isinstance(shading, DictionaryObject)
    function = resolved_get(shading, "/Function")
    assert isinstance(function, DictionaryObject)
    if function_type == 0:
        assert isinstance(function, StreamObject)
        decode = function["/Decode"]
        assert isinstance(decode, ArrayObject)
        assert list(decode) == [1, 0, 1, 0, 1, 0]
        assert function.get_data() == bytes([51, 102, 153, 204, 153, 102])
    elif function_type == 2:
        first = function["/C0"]
        last = function["/C1"]
        assert isinstance(first, ArrayObject)
        assert isinstance(last, ArrayObject)
        assert list(first) == pytest.approx([0.8, 0.6, 0.4])
        assert list(last) == pytest.approx([0.2, 0.4, 0.6])
    elif function_type == 3:
        children = function["/Functions"]
        assert isinstance(children, ArrayObject)
        levels = []
        for child in children:
            value = child.get_object()
            assert isinstance(value, DictionaryObject)
            first = value["/C0"]
            assert isinstance(first, ArrayObject)
            levels.append(float(first[0]))
        assert levels == pytest.approx([0.8, 0.5, 0.2])
    else:
        assert isinstance(function, StreamObject)
        assert (
            function.get_data()
            == b"{ dup dup  1 exch sub 3 -1 roll 1 exch sub 3 -1 roll 1 exch sub 3 -1 roll }"
        )


def test_stitching_child_between_samples_requires_correct_transform(content_pdf: Build) -> None:
    source = _source(content_pdf, 3)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    child_revisions = [
        item for item in plan.object_revisions if any(name == "/C0" for name, _ in item.entries)
    ]
    assert len(child_revisions) == 3
    middle = sorted(child_revisions, key=lambda item: item.ref.number)[1]
    changed = replace(middle, entries=(("/C0", b"[0 0 0]"), *middle.entries[1:]))
    forged = replace(
        plan,
        object_revisions=tuple(
            changed if item.ref == middle.ref else item for item in plan.object_revisions
        ),
    )

    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, forged), forged)


def test_numeric_array_accepts_pdf_comments_and_null_whitespace() -> None:
    assert _number_array(b"[0 % first\r\n\x001]", 2) == [0, 1]


def test_shared_calculator_rejects_conflicting_channel_targets(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_stream(b"{ dup }")
        function.FunctionType = 4
        function.Domain = pikepdf.Array([0, 1])
        function.Range = pikepdf.Array([0, 1])
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=pikepdf.Array([function, function, function]),
            )
        )
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    source = content_pdf(b"/S0 sh", resources=resources)
    plan = plan_bytes(source, SetColor((255, 0, 0)))
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in {item.code for item in plan.blockers}


def test_indirect_shading_cannot_inline_its_function(content_pdf: Build) -> None:
    source = _source(content_pdf, 2)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    with pikepdf.open(BytesIO(source)) as pdf:
        ref = ObjectRef(*pdf.pages[0].obj.Resources.Shading.S0.objgen)
    inline = b"<< /FunctionType 2 /Domain [0 1] /C0 [0.8 0.6 0.4] /C1 [0.2 0.4 0.6] /N 1 >>"
    forged = replace(plan, object_revisions=(ObjectRevision(ref, (("/Function", inline),)),))

    with pytest.raises(VerificationError, match="function reference differs"):
        verify_transform(source, _candidate(source, forged), forged)
