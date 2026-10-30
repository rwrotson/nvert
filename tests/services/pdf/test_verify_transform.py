import hashlib
import sys
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf import (
    InspectionPolicy,
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf.errors import InspectionError, PublicationError, VerificationError
from nvert.services.pdf.types import ContentPatch, DocumentInventory, SourceSpan
from nvert.services.pdf.verify_transform import _PageModel
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]

# Inversion without the implicit canvas; canvases have their own tests.
_INVERT = Invert(canvas="preserve")
_CONTENT = b"0.2 0.4 0.6 rg 0 0 10 10 re f BT /F1 12 Tf (x) Tj ET 0 0 m 5 5 l S"


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source,
        plan.input_sha256,
        plan.revisions,
        isolation=plan.isolation,
        canvases=plan.canvases,
    )


def test_candidate_uses_output_byte_limit(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, _INVERT)
    assert not plan.rejected
    candidate = _candidate(source, plan)
    assert len(candidate) > len(source)
    policy = InspectionPolicy(max_input_bytes=len(source), max_output_bytes=len(candidate))

    verify_transform(source, candidate, plan, policy=policy)

    with pytest.raises(VerificationError, match="output byte limit"):
        verify_transform(
            source, candidate, plan, policy=replace(policy, max_output_bytes=len(candidate) - 1)
        )


def _with_patches(plan: TransformPlan, patches: tuple[ContentPatch, ...]) -> TransformPlan:
    (revision,) = plan.revisions
    return replace(plan, revisions=(replace(revision, patches=patches),))


def _insert(plan: TransformPlan, offset: int, text: bytes) -> TransformPlan:
    (revision,) = plan.revisions
    span = SourceSpan(revision.stream, offset, 0, "color", hashlib.sha256(b"").hexdigest())
    patches = sorted((*revision.patches, ContentPatch(span, text)), key=lambda p: p.source.offset)
    return _with_patches(plan, tuple(patches))


def _rewrite(plan: TransformPlan, old: bytes, new: bytes) -> TransformPlan:
    (revision,) = plan.revisions
    patches = tuple(
        replace(patch, replacement=patch.replacement.replace(old, new))
        for patch in revision.patches
    )
    assert patches != revision.patches
    return _with_patches(plan, patches)


def _replace_token(source: bytes, plan: TransformPlan, token: bytes, new: bytes) -> TransformPlan:
    (revision,) = plan.revisions
    with pikepdf.open(BytesIO(source)) as pdf:
        decoded = pdf.get_object(revision.stream.number, 0).read_bytes()
    offset = decoded.index(token)
    span = SourceSpan(
        revision.stream, offset, len(token), "color", hashlib.sha256(token).hexdigest()
    )
    patches = sorted((*revision.patches, ContentPatch(span, new)), key=lambda p: p.source.offset)
    return _with_patches(plan, tuple(patches))


def _rejects(source: bytes, plan: TransformPlan) -> VerificationError:
    with pytest.raises(VerificationError) as error:
        verify_transform(source, _candidate(source, plan), plan)
    return error.value


def test_valid_inversion_passes_both_verification_layers(content_pdf: Build) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, Invert())

    report = verify_transform(source, _candidate(source, plan), plan)

    assert report.original_prefix
    (canvas,) = plan.canvases
    assert report.changed_objects == (canvas.page, plan.revisions[0].stream, canvas.stream)


def test_multipage_contract_checks_unchanged_page(content_pdf: Build) -> None:
    source = content_pdf(pages=((b"0.2 g 0 0 1 1 re f",), (b"0.4 g 0 0 1 1 re f",)))
    plan = plan_bytes(source, _INVERT, TransformPolicy(pages=(0,)))

    assert not plan.rejected, plan.blockers
    verify_transform(source, _candidate(source, plan), plan)

    faulty = replace(plan, selected_pages=(0, 1), requested_pages=(0, 1))
    with pytest.raises(VerificationError, match="paint color"):
        verify_transform(source, _candidate(source, faulty), faulty)


def test_exact_match_at_a_long_fraction_boundary_verifies(content_pdf: Build) -> None:
    source = content_pdf(
        b"BT /F1 9 Tf (0.1 g) Tj ET % 0.2 g\n0.0019607843137254901960784313725 g 0 0 1 1 re f"
    )
    plan = plan_bytes(
        source,
        Replace((0, 0, 0), (255, 255, 255)),
        TransformPolicy(selector=PaintSelector(text=False)),
    )

    assert plan.revisions
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize(
    ("content", "operation", "selector"),
    [
        ((b"1 0", b" 0 rg 0 0 1 1 re f"), Replace((255, 0, 0), (0, 0, 255)), PaintSelector()),
        ((b"/DeviceRGB cs 0 0 1 1 re f",), _INVERT, PaintSelector()),
        ((b"0 g 0 0 1 1 re f",), Replace((0, 0, 0), (255, 0, 0)), PaintSelector()),
        ((b"0.25 g BT /F1 9 Tf 2 Tr (a) Tj ET 0 0 1 1 re B",), _INVERT, PaintSelector(text=False)),
        ((b"q 0.5 0.5 0.5 rg 0 0 1 1 re f Q 0 0 1 1 re f",), _INVERT, PaintSelector()),
        ((b"0 g BT /F1 9 Tf 3 Tr (z) Tj ET 0 0 1 1 re f",), _INVERT, PaintSelector()),
        ((b"0 g 0 0 1 1 re f",), Replace((0, 0, 0), (128, 128, 128)), PaintSelector()),
    ],
)
def test_valid_plans_verify(
    content_pdf: Build,
    content: tuple[bytes, ...],
    operation: Invert | Replace,
    selector: PaintSelector,
) -> None:
    source = content_pdf(*content)
    plan = plan_bytes(source, operation, TransformPolicy(selector=selector))
    assert plan.revisions

    verify_transform(source, _candidate(source, plan), plan)


def test_stencil_masks_follow_the_fill_color(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        mask = pdf.make_stream(
            b"\x00",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=1,
            Height=1,
            ImageMask=True,
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(M=mask))

    source = content_pdf(b"0.2 g /M Do 0 0 1 1 re f", resources=resources)
    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(paths=False)))

    verify_transform(source, _candidate(source, plan), plan)
    error = _rejects(source, _rewrite(plan, b"0.8 g", b"0.7 g"))
    assert error.check == "paint_contract"


def test_unchanged_plan_requires_identical_bytes(content_pdf: Build) -> None:
    source = content_pdf(b"0 1 0 rg 0 0 1 1 re f")
    plan = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))

    report = verify_transform(source, source, plan)

    assert report.changed_objects == ()
    with pytest.raises(VerificationError, match="identical bytes"):
        verify_transform(source, source + b"\n", plan)


def test_unchanged_plan_must_satisfy_color_contract(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, _INVERT)
    omitted = replace(plan, revisions=(), affected_pages=())

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, source, omitted)


def test_plan_cannot_hide_an_edited_page(content_pdf: Build) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, _INVERT)
    faulty = replace(_rewrite(plan, b"0.8", b"0.7"), affected_pages=())

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, _candidate(source, faulty), faulty)


def test_affected_page_metadata_must_match_revisions(content_pdf: Build) -> None:
    source = content_pdf(b"0.2 g 0 0 1 1 re f")
    plan = plan_bytes(source, _INVERT)

    with pytest.raises(VerificationError, match="affected page metadata"):
        verify_transform(source, _candidate(source, plan), replace(plan, affected_pages=()))


def test_plan_cannot_omit_another_page(content_pdf: Build) -> None:
    source = content_pdf(pages=((b"0.2 g 0 0 1 1 re f",), (b"0.3 g 0 0 1 1 re f",)))
    plan = plan_bytes(source, _INVERT)
    first = replace(plan, revisions=plan.revisions[:1], affected_pages=(0,))

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, _candidate(source, first), first)


def test_unchanged_plan_checks_source_hash(content_pdf: Build) -> None:
    source = content_pdf(b"0 1 0 rg 0 0 1 1 re f")
    plan = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))

    with pytest.raises(VerificationError, match="input hash"):
        verify_transform(source, source, replace(plan, input_sha256="0" * 64))


def test_rejected_plan_cannot_be_verified(content_pdf: Build) -> None:
    source = content_pdf(b"0 0 0 1 k 0 0 1 1 re f")
    plan = plan_bytes(source, _INVERT)

    with pytest.raises(VerificationError, match="rejected plan"):
        verify_transform(source, source, plan)


def test_candidate_that_differs_from_the_plan_fails_the_byte_layer(content_pdf: Build) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, _INVERT)
    other = _rewrite(plan, b"0.8", b"0.7")

    with pytest.raises(VerificationError):
        verify_transform(source, _candidate(source, other), plan)


Mutation = Callable[[bytes, TransformPlan], TransformPlan]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda _s, plan: _rewrite(plan, b"0.8", b"0.7"), id="wrong-color"),
        pytest.param(lambda _s, plan: _rewrite(plan, b"1 G", b"1 g"), id="wrong-target"),
        pytest.param(lambda s, plan: _replace_token(s, plan, b"10 10", b"10 11"), id="geometry"),
        pytest.param(lambda s, plan: _replace_token(s, plan, b"(x)", b"(y)"), id="glyphs"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n2 w\n"), id="extra-operator"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\nq\n"), id="inserted-save"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n0 0 0 1 k\n"), id="cmyk"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n/X cs\n"), id="unknown-space"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n1 cs\n"), id="space-operand"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\ncs\n"), id="space-count"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n1 2 g\n"), id="color-operands"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n0 0 1 1 re f\n"), id="extra-paint"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n/A /B Do\n"), id="bad-xobject"),
        pytest.param(lambda _s, plan: _insert(plan, 30, b"\n/Missing Do\n"), id="no-xobject"),
    ],
)
def test_contract_layer_rejects_a_self_consistent_faulty_plan(
    content_pdf: Build, mutate: Mutation
) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, _INVERT)

    error = _rejects(source, mutate(source, plan))

    assert error.check == "paint_contract"
    assert error.code == RejectionCode.PRESERVATION_CHECK_FAILED


def test_contract_layer_rejects_a_dropped_restore(content_pdf: Build) -> None:
    source = content_pdf(b"0.25 g BT /F1 9 Tf (a) Tj ET 0 0 1 1 re f BT (b) Tj ET")
    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(text=False)))
    (revision,) = plan.revisions
    without_restore = tuple(p for p in revision.patches if p.replacement != b"\n0.25 g\n")

    error = _rejects(source, _with_patches(plan, without_restore))

    assert error.check == "paint_contract"


def test_contract_layer_rejects_an_edited_unselected_paint(content_pdf: Build) -> None:
    source = content_pdf(b"0.25 g BT /F1 9 Tf (a) Tj ET 0 0 1 1 re f")
    paths_only = TransformPolicy(selector=PaintSelector(text=False))
    plan = plan_bytes(source, _INVERT, paths_only)
    everything = plan_bytes(source, _INVERT)

    error = _rejects(source, replace(everything, selector=plan.selector))

    assert error.check == "paint_contract"


def test_contract_layer_rejects_replacement_of_unmatched_colors(content_pdf: Build) -> None:
    source = content_pdf(b"1 0 0 rg 0 0 1 1 re f")
    plan = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))

    error = _rejects(source, replace(plan, operation=Replace((0, 255, 0), (0, 0, 255))))

    assert error.check == "paint_contract"


def test_contract_layer_reports_unreadable_candidate_content(content_pdf: Build) -> None:
    source = content_pdf(_CONTENT)
    plan = _insert(plan_bytes(source, _INVERT), 30, b"\n(open\n")

    error = _rejects(source, plan)

    assert error.check == "paint_contract"


def test_apply_transform_publishes_a_verified_output(content_pdf: Build, tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(_CONTENT))
    plan = plan_bytes(source.read_bytes(), _INVERT)

    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "complete"
    assert result.publication is not None
    output = (tmp_path / "output.pdf").read_bytes()
    assert output.startswith(source.read_bytes())
    assert hashlib.sha256(output).hexdigest() == result.publication.output_sha256


def test_apply_transform_copies_an_unchanged_plan(content_pdf: Build, tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(b"0 1 0 rg 0 0 1 1 re f"))
    plan = plan_bytes(source.read_bytes(), Replace((255, 0, 0), (0, 0, 255)))

    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "unchanged"
    assert (tmp_path / "output.pdf").read_bytes() == source.read_bytes()


def test_apply_transform_rejects_an_incomplete_unchanged_plan(
    content_pdf: Build, tmp_path: Path
) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(b"0.2 g 0 0 1 1 re f"))
    plan = plan_bytes(source.read_bytes(), _INVERT)

    with pytest.raises(VerificationError, match="paint color differs"):
        apply_transform(
            source, replace(plan, revisions=(), affected_pages=()), tmp_path / "out.pdf"
        )

    assert not (tmp_path / "out.pdf").exists()


def test_apply_transform_writes_nothing_for_a_rejected_plan(
    content_pdf: Build, tmp_path: Path
) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(b"0 0 0 1 k 0 0 1 1 re f"))
    plan = plan_bytes(source.read_bytes(), _INVERT)

    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "rejected"
    assert result.publication is None
    assert not (tmp_path / "output.pdf").exists()


def test_apply_transform_rejects_a_changed_source(content_pdf: Build, tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(_CONTENT))
    plan = plan_bytes(source.read_bytes(), _INVERT)
    source.write_bytes(content_pdf(b"0.3 g 0 0 1 1 re f"))

    with pytest.raises(PublicationError) as error:
        apply_transform(source, plan, tmp_path / "output.pdf")

    assert error.value.code == RejectionCode.SOURCE_CHANGED
    assert not (tmp_path / "output.pdf").exists()


def test_apply_transform_publishes_nothing_when_verification_fails(
    content_pdf: Build, tmp_path: Path
) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(content_pdf(_CONTENT))
    faulty = _rewrite(plan_bytes(source.read_bytes(), _INVERT), b"0.8", b"0.7")

    with pytest.raises(VerificationError):
        apply_transform(source, faulty, tmp_path / "output.pdf")

    assert list(tmp_path.iterdir()) == [source]


def test_named_device_spaces_verify(content_pdf: Build) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(
            ColorSpace=pikepdf.Dictionary(
                C0=pikepdf.Array([pikepdf.Name.DeviceRGB]), G0=pikepdf.Name.DeviceGray
            )
        )

    source = content_pdf(
        b"/C0 cs 1 0 0 sc 0 0 1 1 re f /G0 CS 0.2 SC 0 0 m 1 1 l S", resources=resources
    )
    plan = plan_bytes(source, _INVERT)

    verify_transform(source, _candidate(source, plan), plan)


def test_contract_layer_reports_decoding_rejections(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, _INVERT)
    candidate = _candidate(source, plan)

    def refuse(*_args: object, **_kwargs: object) -> list[object]:
        raise InspectionError(RejectionCode.RESOURCE_LIMIT, "page exceeds decoder limit")

    monkeypatch.setattr(sys.modules[verify_transform.__module__], "_page_operations", refuse)

    with pytest.raises(VerificationError) as error:
        verify_transform(source, candidate, plan)

    assert error.value.check == "paint_contract"
    assert error.value.code == RejectionCode.RESOURCE_LIMIT


def test_contract_layer_reports_a_different_paint_count(
    content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(_CONTENT)
    plan = plan_bytes(source, _INVERT)
    run_page = _PageModel.run_page

    def extra_paint(
        model: _PageModel,
        inventory: DocumentInventory,
        page_index: int,
        *,
        skip_canvas: bool = False,
    ) -> None:
        run_page(model, inventory, page_index, skip_canvas=skip_canvas)
        if not model._exact:
            model.paints.append(model.paints[0])

    monkeypatch.setattr(_PageModel, "run_page", extra_paint)

    error = _rejects(source, plan)

    assert error.check == "paint_contract"
    assert str(error) == "paint uses differ"
