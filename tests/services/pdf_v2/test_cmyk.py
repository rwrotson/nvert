import re
from collections.abc import Callable
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf_v2 import (
    Invert,
    RejectionCode,
    SetColor,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf_v2.patches import apply_content_patches
from nvert.services.pdf_v2.profiles import formula_cmyk, formula_screen
from nvert.services.pdf_v2.writer import append_content_batch_revision

type Builder = Callable[[pikepdf.Pdf], object]
type Profile = Callable[..., bytes]

_INVERT = Invert(canvas="preserve")


def _pdf(
    content: bytes,
    *,
    spaces: dict[str, Builder] | None = None,
    states: dict[str, pikepdf.Dictionary] | None = None,
    intent: bytes | None = None,
) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    resources = pikepdf.Dictionary()
    if spaces:
        resources.ColorSpace = pikepdf.Dictionary({k: build(pdf) for k, build in spaces.items()})
    if states:
        resources.ExtGState = pikepdf.Dictionary(states)
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream(content)
    if intent is not None:
        pdf.Root.OutputIntents = pikepdf.Array(
            [
                pikepdf.Dictionary(
                    Type=pikepdf.Name.OutputIntent,
                    S=pikepdf.Name.GTS_PDFX,
                    DestOutputProfile=pdf.make_stream(intent, N=4),
                )
            ]
        )
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _edited(source: bytes, plan: TransformPlan) -> bytes:
    assert not plan.rejected, plan.blockers
    candidate = append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, isolation=plan.isolation, canvases=plan.canvases
    )
    verify_transform(source, candidate, plan)
    (revision,) = plan.revisions
    with pikepdf.open(BytesIO(source)) as pdf:
        decoded = pdf.get_object(revision.stream.number, revision.stream.generation).read_bytes()
    return apply_content_patches(
        decoded, revision.stream, revision.decoded_sha256, revision.patches
    )


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def _with(profile: bytes) -> TransformPolicy:
    return TransformPolicy(cmyk_profile=profile)


_FORMULA = TransformPolicy(cmyk_conversion="formula")


def test_device_cmyk_without_a_profile_is_rejected() -> None:
    plan = plan_bytes(_pdf(b"0 0 0 1 k 0 0 10 10 re f"), _INVERT)

    assert _codes(plan) == [RejectionCode.MISSING_SOURCE_PROFILE]


def test_a_supplied_profile_converts_device_cmyk(cmyk_profile: bytes) -> None:
    source = _pdf(b"0 0 0 1 k 0 0 10 10 re f 0 1 1 0 K 0 0 m 5 5 l S")

    plan = plan_bytes(source, _INVERT, _with(cmyk_profile))

    edited = _edited(source, plan)
    assert edited != b"0 0 0 1 k 0 0 10 10 re f 0 1 1 0 K 0 0 m 5 5 l S"
    assert plan.profiles == ()
    assert plan.cmyk_profile == cmyk_profile
    assert any("CMYK colors" in item for item in plan.assumptions)


def test_targets_outside_the_cmyk_gamut_use_a_device_setter(cmyk_profile: bytes) -> None:
    source = _pdf(b"0 0 0 1 k 0 0 10 10 re f 0 1 1 0 K 0 0 m 5 5 l S")

    blue = plan_bytes(source, SetColor((0, 0, 255)), _with(cmyk_profile))
    inverted = plan_bytes(source, _INVERT, _with(cmyk_profile))

    assert _edited(source, blue) == b"0 0 1 rg 0 0 10 10 re f 0 0 1 RG 0 0 m 5 5 l S"
    # Converted targets keep six places; the coarse test LUT misses exact white.
    edited = _edited(source, inverted)
    assert re.fullmatch(
        rb"1 1 1 rg 0 0 10 10 re f 0 0\.9\d{0,5} 0\.9\d{0,5} RG 0 0 m 5 5 l S", edited
    )


def test_the_output_intent_profile_converts_device_cmyk(cmyk_profile: bytes) -> None:
    source = _pdf(b"0 0 0 0.5 k 0 0 10 10 re f", intent=cmyk_profile)

    plan = plan_bytes(source, _INVERT)

    _edited(source, plan)
    (profile,) = plan.profiles
    assert profile.channels == 4


def test_default_cmyk_takes_precedence(cmyk_profile: bytes, icc_profile: Profile) -> None:
    def default(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(cmyk_profile, N=4)])

    source = _pdf(b"/DeviceCMYK cs 0 0 0 0.5 sc 0 0 10 10 re f", spaces={"/DefaultCMYK": default})

    plan = plan_bytes(source, _INVERT)

    _edited(source, plan)
    assert len(plan.profiles) == 1


def test_icc_cmyk_spaces_convert_through_their_profile(cmyk_profile: bytes) -> None:
    def space(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(cmyk_profile, N=4)])

    source = _pdf(b"/Cs cs 0.2 0.4 0.6 0.1 sc 0 0 10 10 re f", spaces={"/Cs": space})

    plan = plan_bytes(source, _INVERT)

    # The coarse test LUT cannot write the complement back, so a local device setter shows it.
    assert _edited(source, plan) == (
        b"/Cs cs 0.2 0.4 0.6 0.1 sc \n0.274493 0.449789 0.627416 rg\n0 0 10 10 re f\n"
        b"/Cs cs 0.2 0.4 0.6 0.1 sc\n"
    )


def test_indexed_and_separation_spaces_accept_cmyk_bases(cmyk_profile: bytes) -> None:
    def indexed(_pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array(
            [
                pikepdf.Name.Indexed,
                pikepdf.Name.DeviceCMYK,
                1,
                pikepdf.String(b"\0\0\0\xff\0\0\0\0"),
            ]
        )

    source = _pdf(b"/Ix cs 0 sc 0 0 10 10 re f", spaces={"/Ix": indexed})

    plan = plan_bytes(source, _INVERT, _with(cmyk_profile))

    assert _edited(source, plan) == b"/Ix cs 1 sc 0 0 10 10 re f"


@pytest.mark.parametrize("key", ["op", "OP"])
def test_overprint_keeps_cmyk_colors_unchanged(cmyk_profile: bytes, key: str) -> None:
    states = {"/Op": pikepdf.Dictionary({f"/{key}": True})}
    applied = _pdf(b"0 0 0 1 k /Op gs 0 0 10 10 re f", states=states)
    unused = _pdf(b"0 0 0 1 k 0 0 10 10 re f q /Op gs Q", states=states)

    plan = plan_bytes(applied, _INVERT, _with(cmyk_profile))

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]
    assert not plan_bytes(unused, _INVERT, _with(cmyk_profile)).rejected


@pytest.mark.parametrize("intent", [b"/Perceptual", b"/Saturation", b"/AbsoluteColorimetric"])
def test_cmyk_colors_require_the_relative_colorimetric_intent(
    cmyk_profile: bytes, intent: bytes
) -> None:
    source = _pdf(intent + b" ri 0 0 0 1 k 0 0 10 10 re f")

    plan = plan_bytes(source, _INVERT, _with(cmyk_profile))

    assert RejectionCode.UNSUPPORTED_COLOR_SPACE in _codes(plan)


def test_rgb_profiles_accept_perceptual_but_not_absolute(icc_profile: Profile) -> None:
    def space(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(3), N=3)])

    perceptual = _pdf(b"/Perceptual ri /Cs cs 0.2 0.4 0.6 sc 0 0 1 1 re f", spaces={"/Cs": space})
    absolute = _pdf(b"/AbsoluteColorimetric ri /Cs cs 0 0 1 1 re f", spaces={"/Cs": space})
    device = _pdf(b"/AbsoluteColorimetric ri 0.2 g 0 0 1 1 re f")

    assert not plan_bytes(perceptual, _INVERT).rejected
    assert _codes(plan_bytes(absolute, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]
    assert not plan_bytes(device, _INVERT).rejected


def test_two_cmyk_output_intents_need_a_supplied_profile(cmyk_profile: bytes) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    page.obj.Contents = pdf.make_stream(b"0 0 0 1 k 0 0 10 10 re f")
    pdf.Root.OutputIntents = pikepdf.Array(
        [
            pikepdf.Dictionary(DestOutputProfile=pdf.make_stream(cmyk_profile, N=4)),
            pikepdf.Dictionary(DestOutputProfile=pdf.make_stream(cmyk_profile + b"\0", N=4)),
            pikepdf.Dictionary(DestOutputProfile=pikepdf.Dictionary(N=4)),
        ]
    )
    output = BytesIO()
    pdf.save(output)

    assert _codes(plan_bytes(output.getvalue(), _INVERT)) == [RejectionCode.MISSING_SOURCE_PROFILE]
    assert not plan_bytes(output.getvalue(), _INVERT, _with(cmyk_profile)).rejected


def test_apply_transform_verifies_with_the_supplied_profile(
    cmyk_profile: bytes, tmp_path: Path
) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(_pdf(b"0 0 0 0.5 k 0 0 10 10 re f"))
    plan = plan_bytes(source.read_bytes(), _INVERT, _with(cmyk_profile))

    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "complete"


def test_cmyk_profiles_must_be_bytes() -> None:
    with pytest.raises(ValueError, match="bytes"):
        TransformPolicy(cmyk_profile="profile")  # type: ignore[arg-type]


def test_profiles_without_an_inverse_table_still_convert(cmyk_profile: bytes) -> None:
    # Dropping the BToA0 tag entry leaves a profile that converts only toward the screen.
    count = int.from_bytes(cmyk_profile[128:132], "big")
    tags = [cmyk_profile[132 + 12 * i : 144 + 12 * i] for i in range(count)]
    kept = [tag for tag in tags if tag[:4] != b"B2A0"]
    profile = (
        cmyk_profile[:128]
        + len(kept).to_bytes(4, "big")
        + b"".join(kept)
        + b"\0" * 12
        + cmyk_profile[132 + 12 * count :]
    )
    source = _pdf(b"0 0 0 1 k 0 0 10 10 re f")

    plan = plan_bytes(source, _INVERT, _with(profile))

    assert _edited(source, plan) == b"1 1 1 rg 0 0 10 10 re f"


def _decimals(*values: str) -> tuple[Decimal, ...]:
    return tuple(Decimal(value) for value in values)


@pytest.mark.parametrize(
    ("cmyk", "rgb"),
    [
        (("0", "0", "0", "1"), ("0", "0", "0")),
        (("0", "0", "0", "0"), ("1", "1", "1")),
        (("0.2", "0.4", "0", "0.1"), ("0.7", "0.5", "0.9")),
        (("0.7", "0", "0", "0.6"), ("0", "0.4", "0.4")),
    ],
)
def test_the_cmyk_formula_matches_iso_32000(cmyk: tuple[str, ...], rgb: tuple[str, ...]) -> None:
    assert formula_screen(_decimals(*cmyk)) == _decimals(*rgb)


@pytest.mark.parametrize(
    ("rgb", "cmyk"),
    [
        (("1", "1", "1"), ("0", "0", "0", "0")),
        (("0", "0", "0"), ("0", "0", "0", "1")),
        (("0.3", "0.5", "0.1"), ("0.2", "0", "0.4", "0.5")),
    ],
)
def test_the_formula_inverse_removes_all_gray(rgb: tuple[str, ...], cmyk: tuple[str, ...]) -> None:
    encoded = formula_cmyk(_decimals(*rgb))

    assert encoded == _decimals(*cmyk)
    assert formula_screen(encoded) == _decimals(*rgb)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            b"0 0 0 1 k 0 0 10 10 re f 0 1 1 0 K 0 0 m 5 5 l S",
            b"0 0 0 0 k 0 0 10 10 re f 1 0 0 0 K 0 0 m 5 5 l S",
        ),
        (b"0 0 0 0 k 0 0 10 10 re f", b"0 0 0 1 k 0 0 10 10 re f"),
        (b"0.2 0.4 0 0.1 k 0 0 10 10 re f", b"0.2 0 0.4 0.5 k 0 0 10 10 re f"),
    ],
)
def test_the_formula_converts_device_cmyk_without_a_profile(
    content: bytes, expected: bytes
) -> None:
    source = _pdf(content)

    plan = plan_bytes(source, _INVERT, _FORMULA)

    assert _edited(source, plan) == expected
    assert plan.approximate
    assert plan.cmyk_conversion == "formula"
    assert plan.profiles == ()
    assert any("ISO 32000" in item for item in plan.assumptions)
    assert not any("Little CMS" in item and "CMYK" in item for item in plan.assumptions)


def test_profiles_take_precedence_over_the_formula(
    cmyk_profile: bytes, icc_profile: Profile
) -> None:
    def default(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(cmyk_profile, N=4)])

    intent = _pdf(b"0 0 0 0.5 k 0 0 10 10 re f", intent=cmyk_profile)
    space = _pdf(b"/DeviceCMYK cs 0 0 0 0.5 sc 0 0 10 10 re f", spaces={"/DefaultCMYK": default})
    supplied = _pdf(b"0 0 0 1 k 0 0 10 10 re f")
    both = TransformPolicy(cmyk_profile=cmyk_profile, cmyk_conversion="formula")

    for source, policy in ((intent, _FORMULA), (space, _FORMULA), (supplied, both)):
        plan = plan_bytes(source, _INVERT, policy)
        _edited(source, plan)
        assert not plan.approximate
        assert not any("ISO 32000" in item for item in plan.assumptions)


def test_the_formula_has_no_rendering_intent() -> None:
    source = _pdf(b"/Perceptual ri 0 0 0 1 k 0 0 10 10 re f")

    assert _edited(source, plan_bytes(source, _INVERT, _FORMULA)) == (
        b"/Perceptual ri 0 0 0 0 k 0 0 10 10 re f"
    )


def test_indexed_cmyk_entries_convert_with_the_formula() -> None:
    def indexed(_pdf: pikepdf.Pdf) -> object:
        palette = pikepdf.String(b"\0\0\0\xff\0\0\0\0")
        return pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceCMYK, 1, palette])

    source = _pdf(b"/Ix cs 0 sc 0 0 10 10 re f", spaces={"/Ix": indexed})

    assert _edited(source, plan_bytes(source, _INVERT, _FORMULA)) == b"/Ix cs 1 sc 0 0 10 10 re f"


def test_overprint_keeps_formula_colors_unchanged() -> None:
    states = {"/Op": pikepdf.Dictionary(op=True)}
    source = _pdf(b"0 0 0 1 k /Op gs 0 0 10 10 re f", states=states)

    plan = plan_bytes(source, _INVERT, _FORMULA)

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_apply_transform_verifies_formula_colors(tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(_pdf(b"0.2 0.4 0 0.1 k 0 0 10 10 re f"))
    plan = plan_bytes(source.read_bytes(), _INVERT, _FORMULA)

    result = apply_transform(source, plan, tmp_path / "output.pdf")

    assert result.status == "complete"


def test_cmyk_conversion_must_be_known() -> None:
    with pytest.raises(ValueError, match="CMYK conversion"):
        TransformPolicy(cmyk_conversion="naive")  # type: ignore[arg-type]
