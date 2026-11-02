from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zlib import compress

import pikepdf
import pytest

from nvert.services.pdf import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf.errors import VerificationError
from nvert.services.pdf.shadings import ShadingPlanner
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _source(
    content_pdf: Build, kind: int, *, with_function: bool = True, compressed: bool = False
) -> bytes:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        shading: pikepdf.Dictionary | pikepdf.Stream = pikepdf.Dictionary(
            ShadingType=kind,
            ColorSpace=pikepdf.Name.DeviceRGB,
        )
        if kind == 1:
            shading.Domain = pikepdf.Array([0, 1, 0, 1])
        elif kind in (2, 3):
            coords = [0, 0, 100, 100] if kind == 2 else [50, 50, 0, 50, 50, 70]
            shading.Coords = pikepdf.Array(coords)
        else:
            data = b"\x00" * 24
            shading = pdf.make_stream(
                compress(data) if compressed else data,
                **({"Filter": pikepdf.Name.FlateDecode} if compressed else {}),
            )
            shading.ShadingType = kind
            shading.ColorSpace = pikepdf.Name.DeviceRGB
            shading.BitsPerCoordinate = 8
            shading.BitsPerComponent = 8
            if kind != 5:
                shading.BitsPerFlag = 8
            else:
                shading.VerticesPerRow = 2
            shading.Decode = pikepdf.Array([0, 100, 0, 100, 0, 1, 0, 1, 0, 1])
        if with_function:
            if kind == 1:
                function = pdf.make_stream(b"{ pop pop 0.2 0.4 0.6 }")
                function.FunctionType = 4
                function.Domain = pikepdf.Array([0, 1, 0, 1])
                function.Range = pikepdf.Array([0, 1, 0, 1, 0, 1])
                shading.Function = function
            else:
                shading.Function = pdf.make_indirect(
                    pikepdf.Dictionary(
                        FunctionType=2,
                        Domain=pikepdf.Array([0, 1]),
                        C0=pikepdf.Array([0.2, 0.4, 0.6]),
                        C1=pikepdf.Array([0.8, 0.6, 0.4]),
                        N=1,
                    )
                )
            if kind in (4, 5, 6, 7):
                shading.Decode = pikepdf.Array([0, 100, 0, 100, 0, 1])
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=pdf.make_indirect(shading)))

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


@pytest.mark.parametrize("kind", range(1, 8))
def test_shading_types_plan_and_verify(content_pdf: Build, kind: int) -> None:
    source = _source(content_pdf, kind)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert plan.object_revisions
    assert plan.affected_pages == (0,)
    verify_transform(source, _candidate(source, plan), plan)


def _direct_resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    function = pikepdf.Dictionary(
        FunctionType=2, Domain=[0, 1], C0=[0.2, 0.4, 0.6], C1=[0.8, 0.6, 0.4], N=1
    )
    shading = pikepdf.Dictionary(
        ShadingType=2,
        ColorSpace=pikepdf.Name.DeviceRGB,
        Coords=[0, 0, 100, 100],
        Function=function,
    )
    return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))


def test_direct_shading_on_page_publishes_and_verifies(content_pdf: Build) -> None:
    source = content_pdf(b"/S0 sh", resources=_direct_resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert plan.isolation.copies
    verify_transform(source, _candidate(source, plan), plan)


def test_direct_shading_skips_indirect_ownership_scan(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_scan(_self: ShadingPlanner) -> set[object]:
        raise AssertionError("direct shading has no indirect ownership to scan")

    monkeypatch.setattr(ShadingPlanner, "_binding_containers", unexpected_scan)
    plan = plan_bytes(
        content_pdf(b"/S0 sh", resources=_direct_resources), Invert(canvas="preserve")
    )
    assert not plan.rejected, plan.blockers


def test_direct_shading_keeps_unselected_page(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"/S0 sh", resources=_direct_resources)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Resources = pdf.pages[0].obj.Resources
    second.obj.Contents = pdf.make_stream(b"/S0 sh")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_direct_shading_in_form_publishes_and_verifies(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(b"/S0 sh", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        form.BBox = pikepdf.Array([0, 0, 100, 100])
        form.Resources = _direct_resources(pdf)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(F0=form))

    source = content_pdf(b"/F0 Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize("blend", [False, True])
def test_direct_shading_in_appearance_publishes_and_verifies(
    content_pdf: Build, *, blend: bool
) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"0 0 100 100 re n")))
    resources = _direct_resources(pdf)
    if blend:
        resources.ExtGState = pikepdf.Dictionary(G0=pikepdf.Dictionary(BM=pikepdf.Name.Multiply))
    appearance = pdf.make_stream(
        b"/G0 gs /S0 sh" if blend else b"/S0 sh",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=[0, 0, 100, 100],
        Resources=resources,
    )
    annotation = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Square,
            Rect=[0, 0, 100, 100],
            AP=pikepdf.Dictionary(N=appearance),
        )
    )
    pdf.pages[0].obj.Annots = pikepdf.Array([annotation])
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert() if blend else Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    resource_revisions = [
        revision for revision in plan.object_revisions if revision.entries[0][0] == "/Resources"
    ]
    assert len(resource_revisions) == 1
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as result:
        shading = result.pages[0].obj.Annots[0].AP.N.Resources.Shading.S0
        assert [float(value) for value in shading.Function.C0] == pytest.approx([0.8, 0.6, 0.4])
        if blend:
            assert str(result.pages[0].obj.Annots[0].AP.N.Resources.ExtGState.G0.BM) == "/Screen"
    if blend:
        revision = resource_revisions[0]
        wrong = replace(
            revision,
            entries=(("/Resources", revision.entries[0][1].replace(b"/Screen", b"/Multiply")),),
        )
        forged = replace(
            plan,
            object_revisions=tuple(
                wrong if item is revision else item for item in plan.object_revisions
            ),
        )
        with pytest.raises(VerificationError, match="blend mode differs"):
            verify_transform(source, _candidate(source, forged), forged)


def test_shared_form_direct_shading_keeps_unselected_page(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(b"/S0 sh", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        form.BBox = pikepdf.Array([0, 0, 100, 100])
        form.Resources = _direct_resources(pdf)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(F0=form))

    pdf = pikepdf.open(BytesIO(content_pdf(b"/F0 Do", resources=resources)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Resources = pdf.pages[0].obj.Resources
    second.obj.Contents = pdf.make_stream(b"/F0 Do")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_direct_shading_with_indirect_function_keeps_unselected_page(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        result = _direct_resources(pdf)
        result.Shading.S0.Function = pdf.make_indirect(result.Shading.S0.Function)
        return result

    pdf = pikepdf.open(BytesIO(content_pdf(b"/S0 sh", resources=resources)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Resources = pdf.pages[0].obj.Resources
    second.obj.Contents = pdf.make_stream(b"/S0 sh")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_direct_shading_verifier_rejects_wrong_resource_copy(content_pdf: Build) -> None:
    source = content_pdf(b"/S0 sh", resources=_direct_resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    copy = plan.isolation.copies[0]
    name, value = copy.shadings[0]
    wrong = value.replace(b"/C0 [0.8 0.6 0.4]", b"/C0 [0.2 0.4 0.6]")
    assert wrong != value
    forged = replace(
        plan,
        isolation=replace(
            plan.isolation,
            copies=(replace(copy, shadings=((name, wrong),)),),
        ),
    )
    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, forged), forged)


def test_direct_shading_verifier_rejects_unused_changed_binding(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        result = _direct_resources(pdf)
        result.Shading.S1 = _direct_resources(pdf).Shading.S0
        return result

    source = content_pdf(b"/S0 sh", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    copy = plan.isolation.copies[0]
    forged_copy = replace(copy, shadings=(*copy.shadings, ("/S1", copy.shadings[0][1])))
    forged = replace(plan, isolation=replace(plan.isolation, copies=(forged_copy,)))

    with pytest.raises(VerificationError, match="unselected direct shading"):
        verify_transform(source, _candidate(source, forged), forged)


def test_direct_shading_array_inlines_indirect_scalar_functions(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        functions = pikepdf.Array(
            [
                pdf.make_indirect(
                    pikepdf.Dictionary(
                        FunctionType=2,
                        Domain=[0, 1],
                        C0=[value],
                        C1=[value],
                        N=1,
                    )
                )
                for value in (0.2, 0.4, 0.6)
            ]
        )
        shading = pikepdf.Dictionary(
            ShadingType=2,
            ColorSpace=pikepdf.Name.DeviceRGB,
            Coords=[0, 0, 100, 100],
            Function=functions,
        )
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    pdf = pikepdf.open(BytesIO(content_pdf(b"/S0 sh", resources=resources)))
    second = pdf.add_blank_page(page_size=(100, 100))
    second.obj.Resources = pdf.pages[0].obj.Resources
    second.obj.Contents = pdf.make_stream(b"/S0 sh")
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, SetColor((255, 0, 0)), TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_page_selection_rejects_direct_shading_object_changes(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_source(content_pdf, 2)))
    pdf.add_blank_page(page_size=(100, 100))
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(output.getvalue(), Invert(canvas="preserve"), TransformPolicy(pages=(0,)))

    assert plan.rejected
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in [item.code for item in plan.blockers]


def test_verifier_rejects_shading_reassigned_to_unselected_page(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(_source(content_pdf, 2)))
    pdf.add_blank_page(page_size=(100, 100))
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers

    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, plan), replace(plan, selected_pages=(1,)))


@pytest.mark.parametrize("kind", range(4, 8))
def test_mesh_decode_without_function_is_rewritten(content_pdf: Build, kind: int) -> None:
    source = _source(content_pdf, kind, with_function=False)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert any(
        name == "/Decode" for revision in plan.object_revisions for name, _ in revision.entries
    )
    candidate = _candidate(source, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        assert list(pdf.pages[0].obj.Resources.Shading.S0.Decode) == [
            0,
            100,
            0,
            100,
            1,
            0,
            1,
            0,
            1,
            0,
        ]
    verify_transform(source, candidate, plan)


def test_compressed_mesh_preserves_decoded_data(content_pdf: Build) -> None:
    source = _source(content_pdf, 5, with_function=False, compressed=True)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_shading_set_color_and_replacement_boundary(content_pdf: Build) -> None:
    source = _source(content_pdf, 2)
    plan = plan_bytes(source, SetColor((255, 0, 0)))
    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)

    rejected = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))
    assert RejectionCode.UNSUPPORTED_COLOR_CHANGE in {item.code for item in rejected.blockers}


def test_shading_pattern_follows_path_selection(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        pattern = pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))
        return pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=pattern))

    source = content_pdf(b"/Pattern cs /P0 scn 0 0 100 100 re f", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert plan.object_revisions
    verify_transform(source, _candidate(source, plan), plan)

    unselected = plan_bytes(
        source,
        Invert(canvas="preserve"),
        TransformPolicy(selector=PaintSelector(paths=False)),
    )
    assert not unselected.object_revisions


def test_shared_shading_with_unselected_use_is_rejected(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        pattern = pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))
        return pikepdf.Dictionary(
            Pattern=pikepdf.Dictionary(P0=pattern), Shading=pikepdf.Dictionary(S0=shading)
        )

    source = content_pdf(b"/Pattern cs /P0 scn 0 0 100 100 re f /S0 sh", resources=resources)
    policy = TransformPolicy(selector=PaintSelector(paths=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)

    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in {item.code for item in plan.blockers}


def test_shading_referenced_outside_selected_resources_is_rejected(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        pdf.Root.Extra = pdf.make_indirect(pikepdf.Dictionary(Alternate=shading))
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    source = content_pdf(b"/S0 sh", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in {item.code for item in plan.blockers}


def test_shading_object_mutation_is_rejected(content_pdf: Build) -> None:
    source = _source(content_pdf, 2)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    original = plan.object_revisions[0]
    changed = replace(original, entries=(("/C0", b"[0 0 0]"), *original.entries[1:]))
    forged = replace(plan, object_revisions=(changed, *plan.object_revisions[1:]))

    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, forged), forged)


@pytest.mark.parametrize(
    ("kind", "entry", "invalid"),
    [
        (2, "/Background", b"[0.8 0.6]"),
        (5, "/Decode", b"[0 100 0 100 1 0 1 0 1]"),
    ],
)
def test_shading_verifier_rejects_wrong_array_length(
    content_pdf: Build, kind: int, entry: str, invalid: bytes
) -> None:
    source = _source(content_pdf, kind, with_function=kind == 2)
    if kind == 2:
        with pikepdf.open(BytesIO(source)) as pdf:
            pdf.pages[0].obj.Resources.Shading.S0.Background = pikepdf.Array([0.2, 0.4, 0.6])
            output = BytesIO()
            pdf.save(output)
        source = output.getvalue()
    plan = plan_bytes(source, Invert(canvas="preserve"))
    assert not plan.rejected, plan.blockers
    revision = plan.object_revisions[0]
    altered = replace(
        revision,
        entries=tuple(
            (name, invalid if name == entry else value) for name, value in revision.entries
        ),
    )
    forged = replace(plan, object_revisions=(altered, *plan.object_revisions[1:]))

    with pytest.raises(VerificationError, match=r"background differs|mesh Decode differs"):
        verify_transform(source, _candidate(source, forged), forged)


def test_calculator_rewrite_requires_exact_affine_suffix(content_pdf: Build) -> None:
    source = _source(content_pdf, 1)
    plan = plan_bytes(source, Invert(canvas="preserve"))
    (revision,) = [item for item in plan.object_revisions if item.decoded is not None]
    assert revision.decoded is not None
    altered = replace(revision, decoded=revision.decoded[:-1] + b" 0 0 add pop }")
    forged = replace(
        plan,
        object_revisions=tuple(
            altered if item.ref == revision.ref else item for item in plan.object_revisions
        ),
    )

    with pytest.raises(VerificationError, match="calculator program differs"):
        verify_transform(source, _candidate(source, forged), forged)


def test_shading_selector_can_leave_gradient_unchanged(content_pdf: Build) -> None:
    source = _source(content_pdf, 2)
    policy = TransformPolicy(selector=PaintSelector(shadings=False))
    plan = plan_bytes(source, Invert(canvas="preserve"), policy)

    assert not plan.object_revisions
    verify_transform(source, source, plan)


def test_shading_publication_keeps_original_prefix(content_pdf: Build, tmp_path: Path) -> None:
    source = _source(content_pdf, 2)
    path = tmp_path / "source.pdf"
    output = tmp_path / "inverted.pdf"
    path.write_bytes(source)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    result = apply_transform(path, plan, output)

    assert result.status == "complete"
    assert output.read_bytes().startswith(source)


def test_form_shading_inherits_page_resources(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        form = pdf.make_stream(b"/S0 sh", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        form.BBox = pikepdf.Array([0, 0, 100, 100])
        return pikepdf.Dictionary(
            Shading=pikepdf.Dictionary(S0=shading), XObject=pikepdf.Dictionary(F0=form)
        )

    source = content_pdf(b"/F0 Do", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize(
    "state",
    [
        pikepdf.Dictionary(op=True),
        pikepdf.Dictionary(ca=0.5),
        pikepdf.Dictionary(RI=pikepdf.Name.AbsoluteColorimetric),
    ],
)
def test_shading_composition_states_commute_with_inversion(
    content_pdf: Build, state: pikepdf.Dictionary
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        return pikepdf.Dictionary(
            Shading=pikepdf.Dictionary(S0=shading),
            ExtGState=pikepdf.Dictionary(GS0=state),
        )

    source = content_pdf(b"/GS0 gs /S0 sh", resources=resources)
    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def _restructured(source: bytes, change: str) -> bytes:
    with pikepdf.open(BytesIO(source)) as pdf:
        page = pdf.pages[0].obj
        resources = page.Resources
        if change == "inherited":
            pdf.Root.Pages.Resources = resources
            del page["/Resources"]
        elif change == "indirect_resources":
            page.Resources = pdf.make_indirect(resources)
        elif change == "indirect_category":
            resources.Shading = pdf.make_indirect(resources.Shading)
        else:
            shading = resources.Shading.S0
            del resources["/Shading"]
            pattern = pikepdf.Dictionary(PatternType=2, Shading=shading)
            resources.Pattern = pdf.make_indirect(pikepdf.Dictionary(P0=pdf.make_indirect(pattern)))
            page.Contents = pdf.make_stream(b"/Pattern cs /P0 scn 0 0 50 50 re f")
        output = BytesIO()
        pdf.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "change", ["inherited", "indirect_resources", "indirect_category", "indirect_pattern_category"]
)
def test_shadings_resolve_inherited_and_indirect_resources(content_pdf: Build, change: str) -> None:
    source = _restructured(_source(content_pdf, 2), change)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    assert plan.object_revisions
    verify_transform(source, _candidate(source, plan), plan)


def _pattern_and_binding(content_pdf: Build, *, in_form_defaults: bool) -> bytes:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        function = pdf.make_indirect(
            pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1)
        )
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=[0, 0, 100, 100],
                Function=function,
            )
        )
        pattern = pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))
        binding = pdf.make_indirect(pikepdf.Dictionary(Unused=shading))
        if in_form_defaults:
            pdf.Root.AcroForm = pikepdf.Dictionary(
                Fields=pikepdf.Array(), DR=pikepdf.Dictionary(Shading=binding)
            )
            return pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=pattern))
        return pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P0=pattern), Shading=binding)

    return content_pdf(b"/Pattern cs /P0 scn 0 0 50 50 re f", resources=resources)


def test_unused_shading_bindings_do_not_block_a_used_shading(content_pdf: Build) -> None:
    source = _pattern_and_binding(content_pdf, in_form_defaults=False)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)


def test_shading_bound_in_form_default_resources_is_rejected(content_pdf: Build) -> None:
    source = _pattern_and_binding(content_pdf, in_form_defaults=True)

    plan = plan_bytes(source, Invert(canvas="preserve"))

    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in {item.code for item in plan.blockers}
