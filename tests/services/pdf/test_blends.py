from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf import (
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    TransformPolicy,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf.blend_syntax import blend_modes, dual_blend_value
from nvert.services.pdf.errors import VerificationError, WriterError
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.types import ObjectRevision
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]

_CONTENT = b"0.8 0.2 0.2 rg 0 0 50 50 re f /G0 gs 0.2 0.2 0.8 rg 25 25 50 50 re f"


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
        object_revisions=plan.object_revisions,
    )


def _saved(pdf: pikepdf.Pdf) -> bytes:
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _blended(mode: object, *, indirect: bool = True, extra: bytes = b"") -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    state = pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, BM=mode)
    page.obj.Resources = pikepdf.Dictionary(
        ExtGState=pikepdf.Dictionary(G0=pdf.make_indirect(state) if indirect else state)
    )
    page.obj.Contents = pdf.make_stream(_CONTENT + extra)
    return _saved(pdf)


def _modes(candidate: bytes) -> object:
    with pikepdf.open(BytesIO(candidate)) as pdf:
        value = pdf.pages[0].Resources.ExtGState.G0.BM
        return [str(item) for item in value] if isinstance(value, pikepdf.Array) else str(value)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (pikepdf.Name.Multiply, "/Screen"),
        (pikepdf.Name.Lighten, "/Darken"),
        (pikepdf.Name.ColorBurn, "/ColorDodge"),
        (pikepdf.Array([pikepdf.Name.Multiply, pikepdf.Name.Normal]), ["/Screen", "/Normal"]),
    ],
)
def test_inversion_swaps_blend_modes_for_their_duals(mode: object, expected: object) -> None:
    source = _blended(mode)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    assert _modes(candidate) == expected


def test_self_dual_blend_modes_are_unchanged() -> None:
    source = _blended(pikepdf.Name.Overlay)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    assert not any(revision.entries[0][0] == "/BM" for revision in plan.object_revisions)
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    assert _modes(candidate) == "/Overlay"


def test_replacement_keeps_blend_modes() -> None:
    source = _blended(pikepdf.Name.Multiply)
    plan = plan_bytes(source, Replace((204, 51, 51), (0, 0, 0)))
    assert not plan.rejected, plan.blockers
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    assert _modes(candidate) == "/Multiply"


@pytest.mark.parametrize(
    ("operation", "policy", "message"),
    [
        (Invert(canvas="preserve"), TransformPolicy(), "preserved canvas"),
        (Invert(), TransformPolicy(selector=PaintSelector(text=False)), "selective inversion"),
    ],
)
def test_blend_backdrop_must_invert(
    operation: Invert, policy: TransformPolicy, message: str
) -> None:
    plan = plan_bytes(_blended(pikepdf.Name.Multiply), operation, policy)
    assert [blocker.code for blocker in plan.blockers] == [RejectionCode.UNSUPPORTED_BLEND_MODE]
    assert message in plan.blockers[0].message


@pytest.mark.parametrize(
    "mode",
    [
        pikepdf.Name.Difference,
        pikepdf.Name.SoftLight,
        pikepdf.Name.Exclusion,
        pikepdf.Array([]),
        pikepdf.Array([pikepdf.Name.Multiply, pikepdf.Name.Difference]),
    ],
)
def test_blend_modes_without_duals_are_blocked(mode: object) -> None:
    plan = plan_bytes(_blended(mode), Invert())
    assert [blocker.message for blocker in plan.blockers] == ["blend mode has no inversion dual"]


def test_page_resources_need_an_indirect_blend_state() -> None:
    plan = plan_bytes(_blended(pikepdf.Name.Multiply, indirect=False), Invert())
    assert [blocker.message for blocker in plan.blockers] == [
        "blend mode needs an indirect ExtGState"
    ]


def _subtractive_page() -> bytes:
    pdf = pikepdf.open(BytesIO(_blended(pikepdf.Name.Multiply)))
    pdf.pages[0].obj.Group = pikepdf.Dictionary(
        S=pikepdf.Name.Transparency, CS=pikepdf.Name.DeviceCMYK
    )
    return _saved(pdf)


def test_blend_modes_in_subtractive_groups_are_blocked() -> None:
    plan = plan_bytes(_subtractive_page(), Invert())
    assert "non-normal blend mode in a subtractive group" in {
        blocker.message for blocker in plan.blockers
    }


def _form_with_direct_state(*, paint: bytes) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    form = pdf.make_stream(
        b"/G0 gs " + paint,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 100, 100]),
        Resources=pikepdf.Dictionary(
            ExtGState=pikepdf.Dictionary(G0=pikepdf.Dictionary(BM=pikepdf.Name.Multiply, ca=-0.0))
        ),
    )
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F0=form))
    page.obj.Contents = pdf.make_stream(b"0.5 g 0 0 100 100 re f /F0 Do")
    return _saved(pdf)


@pytest.mark.parametrize("paint", [b"1 1 0 rg 0 0 10 10 re f", b"0 0 10 10 re n"])
def test_direct_blend_states_of_forms_are_revised_through_their_resources(paint: bytes) -> None:
    source = _form_with_direct_state(paint=paint)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    assert any(revision.entries[0][0] == "/Resources" for revision in plan.object_revisions)
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        form = pdf.pages[0].Resources.XObject.F0
        assert str(form.Resources.ExtGState.G0.BM) == "/Screen"
        assert form.read_bytes().startswith(b"/G0 gs")


def test_cloned_form_keeps_dual_direct_blend_mode() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    shading = pikepdf.Dictionary(
        ShadingType=2,
        ColorSpace=pikepdf.Name.DeviceRGB,
        Coords=[0, 0, 100, 100],
        Function=pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1),
    )
    form = pdf.make_stream(
        b"/G0 gs /S0 sh",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=[0, 0, 100, 100],
        Resources=pikepdf.Dictionary(
            Shading=pikepdf.Dictionary(S0=shading),
            ExtGState=pikepdf.Dictionary(G0=pikepdf.Dictionary(BM=pikepdf.Name.Multiply)),
        ),
    )
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F0=form))
    page.obj.Contents = pdf.make_stream(b"/F0 Do")
    source = _saved(pdf)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    assert plan.isolation.clones
    candidate = _candidate(source, plan)
    verify_transform(source, candidate, plan)
    with pikepdf.open(BytesIO(candidate)) as output:
        live = output.pages[0].Resources.XObject.F0
        assert str(live.Resources.ExtGState.G0.BM) == "/Screen"


def _forged(plan: TransformPlan, ref_entry: str, raw: bytes) -> TransformPlan:
    revisions = tuple(
        replace(revision, entries=((ref_entry, raw),))
        if revision.entries[0][0] == ref_entry
        else revision
        for revision in plan.object_revisions
    )
    return replace(plan, object_revisions=revisions)


def test_verifier_rejects_a_blend_mode_that_is_not_the_dual() -> None:
    source = _blended(pikepdf.Name.Multiply)
    plan = plan_bytes(source, Invert())
    wrong = _forged(plan, "/BM", b"/Darken")
    with pytest.raises(VerificationError, match="blend mode differs"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_verifier_requires_the_dual_blend_mode() -> None:
    source = _blended(pikepdf.Name.Multiply)
    plan = plan_bytes(source, Invert())
    missing = replace(
        plan,
        object_revisions=tuple(
            item for item in plan.object_revisions if item.entries[0][0] != "/BM"
        ),
    )
    with pytest.raises(VerificationError, match="blend mode differs"):
        verify_transform(source, _candidate(source, missing), missing)


def test_verifier_requires_a_direct_form_blend_revision() -> None:
    source = _form_with_direct_state(paint=b"1 1 0 rg 0 0 10 10 re f")
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    missing = replace(
        plan,
        object_revisions=tuple(
            item for item in plan.object_revisions if item.entries[0][0] != "/Resources"
        ),
    )
    with pytest.raises(VerificationError, match="blend mode differs"):
        verify_transform(source, _candidate(source, missing), missing)


def test_direct_self_dual_blend_needs_no_resource_revision() -> None:
    with pikepdf.open(BytesIO(_form_with_direct_state(paint=b"1 1 0 rg 0 0 10 10 re f"))) as pdf:
        pdf.pages[0].Resources.XObject.F0.Resources.ExtGState.G0.BM = pikepdf.Name.Overlay
        source = _saved(pdf)
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    assert not any(item.entries[0][0] == "/Resources" for item in plan.object_revisions)
    verify_transform(source, _candidate(source, plan), plan)


def test_verifier_rejects_resource_revisions_outside_blend_modes() -> None:
    source = _form_with_direct_state(paint=b"0 0 10 10 re n")
    plan = plan_bytes(source, Invert())
    wrong = _forged(plan, "/Resources", b"<< /ExtGState << /G0 << /BM /Screen /ca 0.5 >> >> >>")
    with pytest.raises(VerificationError, match="blend graphics state changed"):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_verifier_rejects_resource_revisions_of_preserved_canvases() -> None:
    source = _form_with_direct_state(paint=b"0 0 10 10 re n")
    plan = plan_bytes(source, Invert())
    preserved = replace(plan, operation=Invert(canvas="preserve"), canvases=())
    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, preserved), preserved)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"/Multiply", b"/Screen"),
        (b" [ /Hue /Darken ] ", b" [ /Hue /Lighten ] "),
    ],
)
def test_dual_blend_values_keep_their_spelling(raw: bytes, expected: bytes) -> None:
    assert dual_blend_value(raw) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [(b"5 0 R", "direct name"), (b"/Difference", "no inversion dual"), (b"[]", "direct name")],
)
def test_blend_values_reject_unsupported_syntax(raw: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        blend_modes(raw)


def test_object_revisions_of_blend_states_are_plain() -> None:
    source = _blended(pikepdf.Name.Multiply)
    plan = plan_bytes(source, Invert())
    revision = next(item for item in plan.object_revisions if item.entries[0][0] == "/BM")
    assert revision == ObjectRevision(revision.ref, (("/BM", b"/Screen"),))


def _two_state_form() -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    shared = pdf.make_indirect(pikepdf.Dictionary(ca=1))
    form = pdf.make_stream(
        b"/G0 gs /G1 gs /G2 gs 0 0 10 10 re n",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 100, 100]),
        Resources=pikepdf.Dictionary(
            ExtGState=pikepdf.Dictionary(
                G0=pikepdf.Dictionary(BM=pikepdf.Name.Multiply),
                G1=pikepdf.Dictionary(CA=1),
                G2=shared,
            ),
            ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
        ),
    )
    page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F0=form))
    page.obj.Contents = pdf.make_stream(b"0.5 g 0 0 100 100 re f /F0 Do")
    return _saved(pdf)


@pytest.mark.parametrize(
    ("resources", "message"),
    [
        (
            b"<< /ExtGState << /G0 << /BM /Screen >> /G1 << /CA 1 >> /G2 4 0 R >>"
            b" /ProcSet [/Text] >>",
            "outside their blend modes",
        ),
        (
            b"<< /ExtGState << /G0 << /BM /Screen >> /G1 << /CA 0.5 >> /G2 4 0 R >>"
            b" /ProcSet [/PDF] >>",
            "changed outside its blend mode",
        ),
        (
            b"<< /ExtGState << /G0 << /BM /Screen >> /G1 << /CA 1 >> /G2 PAGE >>"
            b" /ProcSet [/PDF] >>",
            "outside their blend modes",
        ),
        (
            b"<< /ExtGState << /G0 << /BM /Multiply >> /G1 << /CA 1 >> /G2 4 0 R >>"
            b" /ProcSet [/PDF] >>",
            "blend mode differs",
        ),
        (
            b"<< /ExtGState << /G0 << /BM 1 >> /G1 << /CA 1 >> /G2 4 0 R >> /ProcSet [/PDF] >>",
            "name or name array",
        ),
    ],
)
def test_verifier_checks_each_direct_blend_state(resources: bytes, message: str) -> None:
    source = _two_state_form()
    plan = plan_bytes(source, Invert())
    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)
    with pikepdf.open(BytesIO(source)) as pdf:
        shared = pdf.pages[0].Resources.XObject.F0.Resources.ExtGState.G2.objgen[0]
        page = pdf.pages[0].objgen[0]
    forged = resources.replace(b"4 0 R", b"%d 0 R" % shared).replace(b"PAGE", b"%d 0 R" % page)
    wrong = _forged(plan, "/Resources", forged)
    with pytest.raises(VerificationError, match=message):
        verify_transform(source, _candidate(source, wrong), wrong)


def test_soft_masks_and_inverted_content_may_not_share_a_blend_state() -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    state = pdf.make_indirect(pikepdf.Dictionary(BM=pikepdf.Name.Multiply))
    group = pdf.make_stream(
        b"/G0 gs 1 g 0 0 10 10 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 100, 100]),
        Group=pikepdf.Dictionary(S=pikepdf.Name.Transparency),
        Resources=pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(G0=state)),
    )
    mask = pikepdf.Dictionary(
        ExtGState=pikepdf.Dictionary(
            M0=pikepdf.Dictionary(SMask=pikepdf.Dictionary(S=pikepdf.Name.Luminosity, G=group)),
            G0=state,
        )
    )
    page.obj.Resources = mask
    page.obj.Contents = pdf.make_stream(b"/M0 gs /G0 gs 0.2 g 0 0 50 50 re f")
    plan = plan_bytes(_saved(pdf), Invert())
    assert RejectionCode.UNSAFE_RESOURCE_ISOLATION in {item.code for item in plan.blockers}


def _form_plan() -> tuple[bytes, TransformPlan, ObjectRevision]:
    source = _form_with_direct_state(paint=b"0 0 10 10 re n")
    plan = plan_bytes(source, Invert())
    revision = next(item for item in plan.object_revisions if item.entries[0][0] == "/Resources")
    return source, plan, revision


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ((("/Resources", b"<< >>"), ("/BBox", b"[0 0 1 1]")), "not resources"),
        ((("/Group", b"<< >>"),), "not resources"),
    ],
)
def test_writer_rejects_unqualified_content_stream_revisions(
    entries: tuple[tuple[str, bytes], ...], message: str
) -> None:
    source, plan, revision = _form_plan()
    with pytest.raises(WriterError, match=message):
        append_content_batch_revision(
            source,
            plan.input_sha256,
            (),
            object_revisions=(replace(revision, entries=entries),),
        )


def test_writer_rejects_repeated_object_revisions() -> None:
    source, plan, revision = _form_plan()
    with pytest.raises(WriterError, match="overlap"):
        append_content_batch_revision(
            source, plan.input_sha256, (), object_revisions=(revision, revision)
        )


def test_writer_merges_resource_revisions_into_content_edits() -> None:
    source = _form_with_direct_state(paint=b"1 1 0 rg 0 0 10 10 re f")
    plan = plan_bytes(source, Invert())
    revision = next(item for item in plan.object_revisions if item.entries[0][0] == "/Resources")
    assert revision.ref in {item.stream for item in plan.revisions}
    added = replace(revision, entries=(("/Resources", b"<< >>"), ("/Extra", b"1")))
    with pytest.raises(WriterError, match="not resources"):
        append_content_batch_revision(
            source, plan.input_sha256, plan.revisions, object_revisions=(added,)
        )
