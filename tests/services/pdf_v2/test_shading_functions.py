from collections.abc import Callable
from dataclasses import replace

import pikepdf
import pytest

from nvert.services.pdf_v2 import Invert, TransformPlan, plan_bytes, verify_transform
from nvert.services.pdf_v2.errors import VerificationError
from nvert.services.pdf_v2.writer import append_content_batch_revision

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


@pytest.mark.parametrize("function_type", [0, 3, 4])
def test_affine_function_rewrites_verify(content_pdf: Build, function_type: int) -> None:
    source = _source(content_pdf, function_type)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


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
