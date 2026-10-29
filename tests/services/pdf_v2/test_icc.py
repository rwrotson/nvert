import hashlib
import re
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from nvert_native import convert_profile_colors
from nvert_native.isolated import NativeWorkerError

from nvert.services.pdf_v2 import (
    Background,
    InspectionPolicy,
    Invert,
    PaintSelector,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    inspect_bytes,
    native,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.decode import IndependentContentDecoder
from nvert.services.pdf_v2.errors import InspectionError, VerificationError
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.profiles import (
    SCREEN_TOLERANCE,
)
from nvert.services.pdf_v2.resolve import SpaceBuilder
from nvert.services.pdf_v2.spaces import SpaceError
from nvert.services.pdf_v2.verify_common import PaintColor
from nvert.services.pdf_v2.verify_transform import _PageModel, _Screens
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Build = Callable[..., bytes]
type Profile = Callable[..., bytes]

_INVERT = Invert(canvas="preserve")
_NUMBERS = re.compile(rb"([0-9.]+) ([0-9.]+) ([0-9.]+) sc")


def _icc_pdf(content: bytes, profile: bytes, *, channels: int = 3, extra: bytes = b"") -> bytes:
    pdf = pikepdf.new()
    stream = pdf.make_stream(profile, N=channels)
    resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(Cs=pikepdf.Array([pikepdf.Name.ICCBased, stream])),
        Font=pikepdf.Dictionary(
            F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
        ),
    )
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream(content + extra)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _stream(source: bytes, plan: TransformPlan) -> bytes:
    (revision,) = plan.revisions
    with pikepdf.open(BytesIO(source)) as pdf:
        decoded = pdf.get_object(revision.stream.number, revision.stream.generation).read_bytes()
    return apply_content_patches(
        decoded, revision.stream, revision.decoded_sha256, revision.patches
    )


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, isolation=plan.isolation, canvases=plan.canvases
    )


def _screen(profile: bytes, channels: int, values: tuple[float, ...]) -> list[float]:
    ((*screen,),) = convert_profile_colors(profile, channels, to_screen=True, values=[list(values)])
    return screen


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def test_invert_rewrites_icc_operands_in_their_profile(icc_profile: Profile) -> None:
    profile = icc_profile(3, 1.8)
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f", profile)

    plan = plan_bytes(source, _INVERT)

    edited = _stream(source, plan)
    match = _NUMBERS.search(edited)
    assert match is not None
    assert edited.startswith(b"/Cs cs ")
    written = tuple(float(item) for item in match.groups())
    expected = [1 - item for item in _screen(profile, 3, (0.2, 0.4, 0.6))]
    assert _screen(profile, 3, written) == pytest.approx(expected, abs=float(SCREEN_TOLERANCE))
    assert plan.counts.operands_changed == 3
    (used,) = plan.profiles
    assert used.channels == 3
    assert used.sha256 == hashlib.sha256(profile).hexdigest()
    assert any("ICCBased" in item and str(plan.lcms_version) in item for item in plan.assumptions)
    assert not any("DeviceRGB" in item for item in plan.assumptions)
    verify_transform(source, _candidate(source, plan), plan)


def test_invert_sets_an_icc_color_after_a_space_reset(icc_profile: Profile) -> None:
    profile = icc_profile(3)
    source = _icc_pdf(b"/Cs cs 0 0 10 10 re f", profile)

    plan = plan_bytes(source, _INVERT)

    edited = _stream(source, plan)
    match = _NUMBERS.fullmatch(edited, len(b"/Cs cs\n"), len(edited) - len(b"\n 0 0 10 10 re f"))
    assert match is not None
    assert edited.startswith(b"/Cs cs\n")
    assert edited.endswith(b"\n 0 0 10 10 re f")
    written = tuple(float(item) for item in match.groups())
    # Rounded colorants map profile white slightly away from screen white.
    assert _screen(profile, 3, written) == pytest.approx([1, 1, 1], abs=float(SCREEN_TOLERANCE))
    verify_transform(source, _candidate(source, plan), plan)


def test_invert_rewrites_gray_icc_colors(icc_profile: Profile, tmp_path: Path) -> None:
    profile = icc_profile(1)
    source_path = tmp_path / "input.pdf"
    source_path.write_bytes(_icc_pdf(b"/Cs CS 0.3 SC 0 0 m 5 5 l S", profile, channels=1))
    plan = plan_bytes(source_path.read_bytes(), _INVERT)

    result = apply_transform(source_path, plan, tmp_path / "output.pdf")

    assert result.status == "complete"
    (written,) = re.findall(rb"([0-9.]+) SC", _stream(source_path.read_bytes(), plan))
    (screen,) = _screen(profile, 1, (float(written),))
    (original,) = _screen(profile, 1, (0.3,))
    assert screen == pytest.approx(1 - original, abs=float(SCREEN_TOLERANCE))


def test_replace_matches_the_screen_color_of_icc_paints(icc_profile: Profile) -> None:
    profile = icc_profile(3)
    source = _icc_pdf(b"/Cs cs 1 0 0 sc 0 0 10 10 re f 0 1 0 sc 0 0 5 5 re f", profile)

    plan = plan_bytes(source, Replace((255, 0, 0), (32, 64, 128)))

    edited = _stream(source, plan)
    match = _NUMBERS.match(edited, len(b"/Cs cs "))
    assert match is not None
    assert edited[match.end() :] == b" 0 0 10 10 re f 0 1 0 sc 0 0 5 5 re f"
    written = tuple(float(item) for item in match.groups())
    screen = _screen(profile, 3, written)
    assert [round(255 * item) for item in screen] == [32, 64, 128]
    verify_transform(source, _candidate(source, plan), plan)


def test_unchanged_icc_paints_need_no_revision(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0 1 0 sc 0 0 10 10 re f", icc_profile(3))

    plan = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))

    assert plan.unchanged
    verify_transform(source, source, plan)


def test_background_recolors_an_icc_background(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 1 1 1 sc 0 0 100 100 re f", icc_profile(3))

    plan = plan_bytes(source, Background((0, 0, 0)))

    assert _stream(source, plan) == b"/Cs cs 0 0 0 sc 0 0 100 100 re f"
    assert plan.counts.backgrounds_recolored == 1
    verify_transform(source, _candidate(source, plan), plan)


def test_targets_outside_the_profile_use_a_device_setter_after_a_reset(
    icc_profile: Profile,
) -> None:
    source = _icc_pdf(b"/Cs cs 0 0 10 10 re f", icc_profile(3, saturation=0.5))

    plan = plan_bytes(source, SetColor((255, 0, 0)))

    assert _stream(source, plan) == b"/Cs cs\n1 0 0 rg\n 0 0 10 10 re f"
    verify_transform(source, _candidate(source, plan), plan)


@pytest.mark.parametrize(
    ("content", "channels", "saturation", "expected"),
    [
        (
            b"/Cs cs 0.5 0.5 0.5 sc 0 0 10 10 re f /Cs cs 0 0 1 1 re f",
            3,
            0.5,
            b"/Cs cs 0.5 0.5 0.5 sc \n1 0 0 rg\n0 0 10 10 re f\n/Cs cs 0.5 0.5 0.5 sc\n"
            b" /Cs cs\n1 0 0 rg\n 0 0 1 1 re f",
        ),
        (
            b"/Cs cs 0.5 sc 0 0 10 10 re f",
            1,
            1.0,
            b"/Cs cs 0.5 sc \n1 0 0 rg\n0 0 10 10 re f\n/Cs cs 0.5 sc\n",
        ),
    ],
)
def test_targets_a_component_instruction_cannot_express_use_local_edits(
    icc_profile: Profile, content: bytes, channels: int, saturation: float, expected: bytes
) -> None:
    profile = icc_profile(channels, saturation=saturation)
    source = _icc_pdf(content, profile, channels=channels)

    plan = plan_bytes(source, SetColor((255, 0, 0)))

    assert _stream(source, plan) == expected
    verify_transform(source, _candidate(source, plan), plan)


def test_local_edits_restore_the_icc_color(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f BT /F1 9 Tf (a) Tj ET", icc_profile(3))

    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(text=False)))

    edited = _stream(source, plan)
    assert re.fullmatch(
        rb"/Cs cs 0\.2 0\.4 0\.6 sc \n[0-9. ]+ rg\n0 0 10 10 re f\n/Cs cs 0\.2 0\.4 0\.6 sc\n"
        rb" BT /F1 9 Tf \(a\) Tj ET",
        edited,
    )
    verify_transform(source, _candidate(source, plan), plan)


def test_rejected_profiles_block_only_selected_paints(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f", b"not a profile")

    plan = plan_bytes(source, _INVERT)
    unselected = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(paths=False)))

    (blocker,) = plan.blockers
    assert blocker.code == RejectionCode.UNSUPPORTED_COLOR_SPACE
    assert blocker.message == "invalid ICC profile"
    assert blocker.offset == len(b"/Cs cs 0.2 0.4 0.6 ")
    assert unselected.unchanged
    assert unselected.profiles == ()


def test_oversized_profiles_are_resource_limits(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0 0 1 1 re f", b"\0" * (4 * 1024 * 1024 + 1))

    with pytest.raises(InspectionError) as error:
        plan_bytes(source, _INVERT)

    assert error.value.code == RejectionCode.RESOURCE_LIMIT


def test_absolute_intent_is_rejected(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs /AbsoluteColorimetric ri 0 0 1 1 re f", icc_profile(3))

    assert _codes(plan_bytes(source, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]


def test_verifier_rejects_a_wrong_icc_encoding(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f", icc_profile(3))
    plan = plan_bytes(source, _INVERT)
    (revision,) = plan.revisions
    first, *rest = revision.patches
    wrong = replace(first, replacement=b"0.5")
    forged = replace(plan, revisions=(replace(revision, patches=(wrong, *rest)),))

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, _candidate(source, forged), forged)


def test_verifier_rejects_a_device_color_for_an_icc_target(icc_profile: Profile) -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f", icc_profile(3, 1.8))
    plan = plan_bytes(source, _INVERT)
    (revision,) = plan.revisions
    patches = tuple(replace(patch, replacement=b"0.8") for patch in revision.patches)
    forged = replace(plan, revisions=(replace(revision, patches=patches),))

    with pytest.raises(VerificationError, match="paint color differs"):
        verify_transform(source, _candidate(source, forged), forged)


def test_targets_just_outside_the_profile_use_a_device_setter(icc_profile: Profile) -> None:
    # The rounded test colorants put pure blue about 0.0013 outside the profile's gamut.
    source = _icc_pdf(b"/Cs cs 1 0 0 sc 0 0 10 10 re f", icc_profile(3))

    plan = plan_bytes(source, Replace((255, 0, 0), (0, 0, 255)))

    assert _stream(source, plan) == b"/Cs cs 1 0 0 sc \n0 0 1 rg\n0 0 10 10 re f\n/Cs cs 1 0 0 sc\n"
    verify_transform(source, _candidate(source, plan), plan)


def test_native_color_failures_become_inspection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_requests: object, _policy: object) -> None:
        raise NativeWorkerError("WORKER_TIMEOUT", "slow")

    monkeypatch.setattr(native, "convert_colors_isolated", fail)

    with pytest.raises(InspectionError) as error:
        native.convert_profile_colors([], InspectionPolicy())

    assert error.value.code == RejectionCode.RESOURCE_LIMIT


def test_verifier_converts_only_paints_the_operation_selects() -> None:
    source = _icc_pdf(
        b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f 0.25 g BT /F1 9 Tf (a) Tj ET", b"not a profile"
    )
    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(paths=False)))

    verify_transform(source, _candidate(source, plan), plan)

    assert plan.profiles == ()
    assert plan.counts.paints_changed == 1


def test_verifier_rejects_selected_paints_in_rejected_profiles() -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f", b"not a profile")
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    builder = SpaceBuilder(decoder)
    model = _PageModel(decoder, builder, exact=True)
    model.run_page(inventory, 0)
    screens = _Screens.load((builder, builder), ([model], [model]), InspectionPolicy())
    color = model.paints[0].fill
    assert color is not None

    with pytest.raises(VerificationError, match="no screen color"):
        screens.screen(color, 0)
    with pytest.raises(VerificationError, match="no resolved color space"):
        screens.screen(
            PaintColor("Unresolved", (), SpaceError(RejectionCode.MISSING_RESOURCE, "x")), 0
        )


def test_rejected_profiles_block_each_color_op_once() -> None:
    source = _icc_pdf(b"/Cs cs 0.2 0.4 0.6 sc 0 0 10 10 re f 0 0 5 5 re f", b"not a profile")

    plan = plan_bytes(source, _INVERT)

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]
