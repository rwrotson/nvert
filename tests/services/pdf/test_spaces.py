import math
import re
from collections.abc import Callable
from decimal import Decimal
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf import (
    Background,
    InspectionPolicy,
    Invert,
    PaintSelector,
    RejectionCode,
    SetColor,
    TransformPlan,
    TransformPolicy,
    inspect_bytes,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf import planner as planner_module
from nvert.services.pdf.colors import ColorValue
from nvert.services.pdf.decode import IndependentContentDecoder
from nvert.services.pdf.errors import VerificationError
from nvert.services.pdf.patches import apply_content_patches
from nvert.services.pdf.profiles import SCREEN_TOLERANCE, ScreenTable
from nvert.services.pdf.resolve import SpaceBuilder, encode_color, lookup_name, screen_color
from nvert.services.pdf.spaces import (
    CieSpace,
    CieSpec,
    ColorantSpace,
    DeviceSpace,
    IndexedSpace,
    Space,
    SpaceError,
    channels,
    family_name,
    initial_components,
    resolve_color,
)
from nvert.services.pdf.writer import append_content_batch_revision

type Profile = Callable[..., bytes]
type Builder = Callable[[pikepdf.Pdf], object]

_INVERT = Invert(canvas="preserve")
_D65 = [0.9505, 1.0, 1.089]
_SRGB_MATRIX = [0.4124, 0.2126, 0.0193, 0.3576, 0.7152, 0.1192, 0.1805, 0.0722, 0.9505]


def _pdf(
    content: bytes, spaces: dict[str, Builder], extra: dict[str, Builder] | None = None
) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    color_spaces = pikepdf.Dictionary({name: build(pdf) for name, build in spaces.items()})
    resources = pikepdf.Dictionary(ColorSpace=color_spaces)
    for key, build in (extra or {}).items():
        resources[key] = build(pdf)
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _candidate(source: bytes, plan: TransformPlan) -> bytes:
    return append_content_batch_revision(
        source, plan.input_sha256, plan.revisions, isolation=plan.isolation, canvases=plan.canvases
    )


def _verified(source: bytes, plan: TransformPlan) -> bytes:
    assert not plan.rejected, plan.blockers
    candidate = source if plan.unchanged else _candidate(source, plan)
    verify_transform(source, candidate, plan)
    if plan.unchanged:
        return b""
    (revision,) = plan.revisions
    with pikepdf.open(BytesIO(source)) as pdf:
        decoded = pdf.get_object(revision.stream.number, revision.stream.generation).read_bytes()
    return apply_content_patches(
        decoded, revision.stream, revision.decoded_sha256, revision.patches
    )


def _codes(plan: TransformPlan) -> list[RejectionCode]:
    return [blocker.code for blocker in plan.blockers]


def _indexed(lookup: bytes, base: object = pikepdf.Name.DeviceRGB) -> Builder:
    hival = len(lookup) // 3 - 1
    return lambda _pdf: pikepdf.Array([pikepdf.Name.Indexed, base, hival, pikepdf.String(lookup)])


def _separation(alternate: object, function: Builder, name: str = "/Spot") -> Builder:
    return lambda pdf: pikepdf.Array(
        [pikepdf.Name.Separation, pikepdf.Name(name), alternate, function(pdf)]
    )


def _linear(c0: list[float], c1: list[float]) -> Builder:
    return lambda _pdf: pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=c0, C1=c1, N=1)


def _calrgb(_pdf: pikepdf.Pdf) -> object:
    return pikepdf.Array(
        [
            pikepdf.Name.CalRGB,
            pikepdf.Dictionary(WhitePoint=_D65, Gamma=[2.2] * 3, Matrix=_SRGB_MATRIX),
        ]
    )


def _calgray(_pdf: pikepdf.Pdf) -> object:
    return pikepdf.Array([pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=_D65, Gamma=2.2)])


def _lab(_pdf: pikepdf.Pdf) -> object:
    return pikepdf.Array(
        [pikepdf.Name.Lab, pikepdf.Dictionary(WhitePoint=_D65, Range=[-128, 127, -128, 127])]
    )


def test_indexed_colors_select_the_entry_that_shows_the_target() -> None:
    source = _pdf(b"/Ix cs 0 sc 0 0 10 10 re f", {"/Ix": _indexed(b"\x00\x00\x00\xff\xff\xff")})

    plan = plan_bytes(source, _INVERT)

    assert _verified(source, plan) == b"/Ix cs 1 sc 0 0 10 10 re f"


def test_indexed_colors_without_the_target_entry_use_local_edits() -> None:
    source = _pdf(b"/Ix cs 0 sc 0 0 10 10 re f", {"/Ix": _indexed(b"\x00\x00\x00\xff\x00\x00")})

    assert _verified(source, plan_bytes(source, _INVERT)) == (
        b"/Ix cs 0 sc \n1 1 1 rg\n0 0 10 10 re f\n/Ix cs 0 sc\n"
    )


def test_indexed_colors_with_a_cie_base_convert_their_entries(icc_profile: Profile) -> None:
    def base(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(3), N=3)])

    def space(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array(
            [pikepdf.Name.Indexed, base(pdf), 1, pikepdf.String(b"\x00" * 3 + b"\xff" * 3)]
        )

    source = _pdf(b"/Ix cs 0.2 sc 0 0 10 10 re f", {"/Ix": space})

    plan = plan_bytes(source, _INVERT)

    assert _verified(source, plan) == b"/Ix cs 1 sc 0 0 10 10 re f"
    assert len(plan.profiles) == 1


def test_indexed_lab_entries_decode_through_the_lab_range() -> None:
    def space(_pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array(
            [pikepdf.Name.Indexed, _lab(_pdf), 1, pikepdf.String(b"\x00\x80\x80\xff\x80\x80")]
        )

    source = _pdf(b"/Ix cs 1 sc 0 0 10 10 re f", {"/Ix": space})

    plan = plan_bytes(source, SetColor((255, 255, 255)))

    assert plan.unchanged


def test_indexed_lookup_streams_are_decoded() -> None:
    def space(pdf: pikepdf.Pdf) -> object:
        lookup = pdf.make_stream(b"\x00\x00\x00\xff\xff\xff")
        return pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, lookup])

    source = _pdf(b"/Ix cs 1 sc 0 0 10 10 re f", {"/Ix": space})

    assert _verified(source, plan_bytes(source, _INVERT)) == b"/Ix cs 0 sc 0 0 10 10 re f"


def test_fractional_indexes_are_accepted_below_one_half() -> None:
    lookup = b"\x00\x00\x00\xff\xff\xff"
    accepted = _pdf(b"/Ix cs 0.25 sc 0 0 10 10 re f", {"/Ix": _indexed(lookup)})
    ambiguous = _pdf(b"/Ix cs 0.5 sc 0 0 10 10 re f", {"/Ix": _indexed(lookup)})

    assert _verified(accepted, plan_bytes(accepted, _INVERT)) == b"/Ix cs 1 sc 0 0 10 10 re f"
    assert _codes(plan_bytes(ambiguous, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]


@pytest.mark.parametrize("name", ["/Spot", "/All"])
def test_separation_colors_change_family_after_a_reset(name: str) -> None:
    source = _pdf(
        b"/Sp cs 0 0 10 10 re f",
        {"/Sp": _separation(pikepdf.Name.DeviceRGB, _linear([1, 1, 1], [1, 0, 0]), name)},
    )

    plan = plan_bytes(source, _INVERT)

    assert _verified(source, plan) == b"/Sp cs\n0 1 1 rg\n 0 0 10 10 re f"
    assert any("Separation" in item for item in plan.assumptions)


def test_separation_components_change_family_around_each_paint() -> None:
    source = _pdf(
        b"/Sp cs 0.5 sc 0 0 10 10 re f 1 sc 0 0 5 5 re f 0 0 m 5 5 l S",
        {"/Sp": _separation(pikepdf.Name.DeviceRGB, _linear([1, 1, 1], [1, 0, 0]))},
    )

    # Each paint gets a device setter and a restore, so later components keep the tint space.
    assert _verified(source, plan_bytes(source, _INVERT)) == (
        b"\n1 G\n/Sp cs 0.5 sc \n0 0.5 0.5 rg\n0 0 10 10 re f\n/Sp cs 0.5 sc\n 1 sc "
        b"\n0 1 1 rg\n0 0 5 5 re f\n/Sp cs 1 sc\n 0 0 m 5 5 l S"
    )


def _form_using_the_callers_space(form_resources: dict[str, Builder]) -> bytes:
    def form(pdf: pikepdf.Pdf) -> object:
        return pikepdf.Dictionary(
            Fm=pdf.make_stream(
                b"0.5 sc 0 0 10 10 re f",
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Form,
                BBox=[0, 0, 100, 100],
                Resources=pikepdf.Dictionary(
                    ColorSpace=pikepdf.Dictionary({k: v(pdf) for k, v in form_resources.items()})
                ),
            )
        )

    spot = _separation(pikepdf.Name.DeviceRGB, _linear([1, 1, 1], [1, 0, 0]))
    return _pdf(b"/Sp cs /Fm Do", {"/Sp": spot}, {"/XObject": form})


@pytest.mark.parametrize(
    "form_resources",
    [{}, {"/Sp": _separation(pikepdf.Name.DeviceRGB, _linear([0, 0, 0], [0, 1, 0]))}],
)
def test_restores_never_name_a_space_from_the_callers_resources(
    form_resources: dict[str, Builder],
) -> None:
    source = _form_using_the_callers_space(form_resources)

    plan = plan_bytes(source, _INVERT)

    assert _codes(plan) == [RejectionCode.UNSAFE_RESOURCE_ISOLATION]


def test_verification_rejects_edited_space_names_that_do_not_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _form_using_the_callers_space({})
    monkeypatch.setattr(planner_module._PagePlanner, "_named_restore", lambda _self, _source: None)
    plan = plan_bytes(source, _INVERT)

    with pytest.raises(VerificationError, match="does not resolve"):
        verify_transform(source, _candidate(source, plan), plan)


def test_unchanged_separation_colors_verify() -> None:
    source = _pdf(
        b"/Sp cs 0.5 sc 0 0 10 10 re f",
        {"/Sp": _separation(pikepdf.Name.DeviceGray, _linear([1], [0]))},
    )

    plan = plan_bytes(source, _INVERT)

    assert plan.unchanged
    _verified(source, plan)


@pytest.mark.parametrize("name", ["/Spot", "/All"])
def test_overprint_blocks_replacing_colorant_colors(name: str) -> None:
    source = _pdf(
        b"/Op gs /Sp cs 0 0 10 10 re f",
        {"/Sp": _separation(pikepdf.Name.DeviceRGB, _linear([1, 1, 1], [1, 0, 0]), name)},
        {"/ExtGState": lambda _pdf: pikepdf.Dictionary(Op=pikepdf.Dictionary(op=True))},
    )

    assert _codes(plan_bytes(source, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_overprint_blocks_local_colorant_edits() -> None:
    source = _pdf(
        b"/Sp cs /Op gs 0 0 10 10 re f BT /F1 9 Tf (a) Tj ET",
        {"/Sp": _separation(pikepdf.Name.DeviceRGB, _linear([1, 1, 1], [1, 0, 0]))},
        {
            "/ExtGState": lambda _pdf: pikepdf.Dictionary(Op=pikepdf.Dictionary(op=True)),
            "/Font": lambda _pdf: pikepdf.Dictionary(
                F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
            ),
        },
    )

    plan = plan_bytes(source, _INVERT, TransformPolicy(selector=PaintSelector(text=False)))

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_devicen_calculator_tints_are_evaluated() -> None:
    def space(pdf: pikepdf.Pdf) -> object:
        tint = pdf.make_stream(b"{ add 2 div }", FunctionType=4, Domain=[0, 1, 0, 1], Range=[0, 1])
        return pikepdf.Array(
            [pikepdf.Name.DeviceN, [pikepdf.Name.A, pikepdf.Name.B], pikepdf.Name.DeviceGray, tint]
        )

    source = _pdf(b"/Dn cs 0 0 5 5 re f", {"/Dn": space})

    assert _verified(source, plan_bytes(source, _INVERT)) == b"/Dn cs\n0 g\n 0 0 5 5 re f"


def test_none_colorants_paint_nothing_and_stay_unchanged() -> None:
    source = _pdf(
        b"/No cs 1 sc 0 0 10 10 re f 0.2 g 0 0 1 1 re f",
        {"/No": _separation(pikepdf.Name.DeviceGray, _linear([1], [0]), "/None")},
    )

    plan = plan_bytes(source, _INVERT)

    assert _verified(source, plan) == b"/No cs 1 sc 0 0 10 10 re f 0.8 g 0 0 1 1 re f"


def test_none_colorant_with_cmyk_alternate_needs_no_profile() -> None:
    source = _pdf(
        b"/No cs 0.5 sc 0 0 10 10 re f",
        {"/No": _separation(pikepdf.Name.DeviceCMYK, _linear([0] * 4, [1] * 4), "/None")},
    )

    assert _verified(source, plan_bytes(source, _INVERT)) == b""


@pytest.mark.parametrize(
    "program",
    [
        b"{" + b"true {" * 1200 + b"1" + b"} if" * 1200 + b"}",
        b"{" + b"9" * 400 + b" 2 mod}",
    ],
)
def test_colorant_calculator_limits_reject_the_plan(program: bytes) -> None:
    def space(pdf: pikepdf.Pdf) -> object:
        function = pdf.make_stream(program, FunctionType=4, Domain=[0, 1], Range=[0, 1])
        return pikepdf.Array(
            [pikepdf.Name.Separation, pikepdf.Name.Spot, pikepdf.Name.DeviceGray, function]
        )

    source = _pdf(b"/Spot cs 0.5 sc 0 0 10 10 re f", {"/Spot": space})

    assert _codes(plan_bytes(source, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]


@pytest.mark.parametrize(
    ("space", "content"),
    [
        (_calrgb, b"/S cs 0.2 0.4 0.6 sc"),
        (_calgray, b"/S cs 0.3 sc"),
        (_lab, b"/S cs 50 20 -30 sc"),
    ],
)
def test_cie_colors_are_rewritten_in_their_space(space: Builder, content: bytes) -> None:
    source = _pdf(content + b" 0 0 10 10 re f", {"/S": space})

    plan = plan_bytes(source, _INVERT)

    edited = _verified(source, plan)
    assert edited.startswith(b"/S cs ")
    assert edited.endswith(b" sc 0 0 10 10 re f")
    assert edited != content + b" 0 0 10 10 re f"
    assert any("CalGray, CalRGB, and Lab" in item for item in plan.assumptions)


@pytest.mark.parametrize("gamma", [1.0, 2.2])
def test_calgray_inversion_follows_declared_gamma(gamma: float) -> None:
    source_component = 0.1

    def space(_pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array(
            [pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=_D65, Gamma=gamma)]
        )

    source = _pdf(b"/S cs 0.1 sc 0 0 10 10 re f", {"/S": space})
    edited = _verified(source, plan_bytes(source, _INVERT))
    match = re.match(rb"/S cs ([0-9.]+) sc", edited)
    assert match is not None
    actual = float(match.group(1))

    linear = source_component**gamma
    shown = 12.92 * linear if linear <= 0.0031308 else 1.055 * linear ** (1 / 2.4) - 0.055
    target = 1 - shown
    target_linear = target / 12.92 if target <= 0.04045 else ((target + 0.055) / 1.055) ** 2.4
    expected = target_linear ** (1 / gamma)
    assert math.isclose(actual, expected, abs_tol=0.01)


def test_default_rgb_remaps_device_colors(icc_profile: Profile) -> None:
    source = _pdf(
        b"0.2 0.4 0.6 rg 0 0 10 10 re f",
        {
            "/DefaultRGB": lambda pdf: pikepdf.Array(
                [pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(3, 1.8), N=3)]
            )
        },
    )

    plan = plan_bytes(source, _INVERT)

    edited = _verified(source, plan)
    assert re.fullmatch(rb"[0-9.]+ [0-9.]+ [0-9.]+ rg 0 0 10 10 re f", edited)
    assert edited != b"0.8 0.6 0.4 rg 0 0 10 10 re f"


def test_default_gray_remaps_the_initial_color_and_canvas(icc_profile: Profile) -> None:
    source = _pdf(
        b"0 0 10 10 re f",
        {
            "/DefaultGray": lambda pdf: pikepdf.Array(
                [pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(1), N=1)]
            )
        },
    )

    plan = plan_bytes(source, Invert())
    verify_transform(source, _candidate(source, plan), plan)

    assert plan.canvases


def test_canvas_colors_a_default_rgb_space_cannot_show_are_rejected(
    icc_profile: Profile,
) -> None:
    def narrow(pdf: pikepdf.Pdf) -> object:
        profile = pdf.make_stream(icc_profile(3, saturation=0.5), N=3)
        return pikepdf.Array([pikepdf.Name.ICCBased, profile])

    source = _pdf(b"", {"/DefaultRGB": narrow})

    assert _codes(plan_bytes(source, Background((255, 0, 0)))) == [
        RejectionCode.AMBIGUOUS_BACKGROUND
    ]


def test_default_spaces_identical_to_device_spaces_change_nothing() -> None:
    source = _pdf(b"0.2 g 0 0 10 10 re f", {"/DefaultGray": lambda _pdf: pikepdf.Name.DeviceGray})

    assert _verified(source, plan_bytes(source, _INVERT)) == b"0.8 g 0 0 10 10 re f"


def test_default_rgb_targets_outside_the_default_are_rejected(icc_profile: Profile) -> None:
    source = _pdf(
        b"0.5 g 0 0 10 10 re f",
        {
            "/DefaultRGB": lambda pdf: pikepdf.Array(
                [pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(3, saturation=0.5), N=3)]
            )
        },
    )

    assert _codes(plan_bytes(source, SetColor((255, 0, 0)))) == [
        RejectionCode.UNSUPPORTED_COLOR_CHANGE
    ]


def test_restoring_a_device_color_in_another_default_scope_is_rejected(
    icc_profile: Profile,
) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(100, 100))
    form = pdf.make_stream(
        b"0 0 10 10 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=[0, 0, 100, 100],
    )
    form.Resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(
            DefaultRGB=pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(icc_profile(3), N=3)])
        )
    )
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1)
    page.obj.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Fm=form), Font=pikepdf.Dictionary(F1=font)
    )
    page.obj.Contents = pdf.make_stream(b"0.2 0.4 0.6 rg /Fm Do BT /F1 9 Tf (a) Tj ET")
    output = BytesIO()
    pdf.save(output)

    plan = plan_bytes(
        output.getvalue(), _INVERT, TransformPolicy(selector=PaintSelector(text=False))
    )

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_CHANGE]


def test_background_on_an_indexed_background_selects_an_entry() -> None:
    source = _pdf(b"/Ix cs 1 sc 0 0 100 100 re f", {"/Ix": _indexed(b"\x00\x00\x00\xff\xff\xff")})

    plan = plan_bytes(source, Background((0, 0, 0)))

    assert _verified(source, plan) == b"/Ix cs 0 sc 0 0 100 100 re f"


@pytest.mark.parametrize(
    ("space", "code"),
    [
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, pikepdf.String(b"\x00")]
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            lambda _pdf: pikepdf.Array(
                [
                    pikepdf.Name.CalGray,
                    pikepdf.Dictionary(WhitePoint=_D65, BlackPoint=[0.1, 0.1, 0.1]),
                ]
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=[1, 1])]
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=_D65, Gamma=pikepdf.Name.G)]
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.CalGray, pikepdf.Dictionary(WhitePoint=[0.9, 0.9, 1])]
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            _separation(pikepdf.Name.DeviceRGB, _linear([1], [0])),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
        (
            _separation(
                pikepdf.Name.DeviceGray,
                lambda _pdf: pikepdf.Dictionary(FunctionType=9, Domain=[0, 1]),
            ),
            RejectionCode.UNSUPPORTED_COLOR_SPACE,
        ),
    ],
)
def test_unqualified_spaces_block_selected_paints(space: Builder, code: RejectionCode) -> None:
    source = _pdf(b"/S cs 0 0 10 10 re f", {"/S": space})

    assert code in _codes(plan_bytes(source, _INVERT))


def test_devicen_mixing_none_with_colorants_is_rejected() -> None:
    def space(_pdf: pikepdf.Pdf) -> object:
        return pikepdf.Array(
            [
                pikepdf.Name.DeviceN,
                [pikepdf.Name("/None"), pikepdf.Name.A],
                pikepdf.Name.DeviceGray,
                pikepdf.Dictionary(FunctionType=2, Domain=[0, 1, 0, 1], N=1),
            ]
        )

    source = _pdf(b"/S cs 0 0 10 10 re f", {"/S": space})

    assert RejectionCode.UNSUPPORTED_COLOR_SPACE in _codes(plan_bytes(source, _INVERT))


def _builder(source: bytes) -> tuple[SpaceBuilder, pikepdf.Dictionary | object]:
    inventory = inspect_bytes(source)
    decoder = IndependentContentDecoder(source, inventory)
    resources = decoder.reader.pages[0]["/Resources"].get_object()
    return SpaceBuilder(decoder), resources


def _named(space: Builder, name: bytes = b"/S") -> Space:
    builder, resources = _builder(_pdf(b"", {"/S": space}))
    return builder.named(resources, name)  # type: ignore[arg-type]


def test_space_builder_resolves_names_and_caches_spaces() -> None:
    builder, resources = _builder(
        _pdf(b"", {"/S": _calrgb, "/D": lambda _pdf: pikepdf.Name.DeviceRGB})
    )

    first = builder.named(resources, b"/S")  # type: ignore[arg-type]

    assert first is builder.named(resources, b"/S")  # type: ignore[arg-type]
    assert builder.named(resources, b"/D") == DeviceSpace("DeviceRGB")  # type: ignore[arg-type]
    assert builder.named(resources, b"/DeviceGray") == DeviceSpace("DeviceGray")  # type: ignore[arg-type]
    with pytest.raises(SpaceError) as missing:
        builder.named(resources, b"/Gone")  # type: ignore[arg-type]
    assert missing.value.code == RejectionCode.MISSING_RESOURCE
    assert lookup_name(None, b"/S") is None


@pytest.mark.parametrize(
    ("space", "message"),
    [
        (lambda _pdf: pikepdf.Name.DeviceCMYK, "source profile"),
        (lambda _pdf: pikepdf.Array([pikepdf.Name.Pattern, 1, 2]), "Pattern space"),
        (lambda _pdf: pikepdf.Array([]), "name or array"),
        (
            lambda _pdf: pikepdf.Array([pikepdf.Name.DeviceRGB, pikepdf.Name.DeviceGray]),
            "unsupported",
        ),
        (lambda _pdf: pikepdf.Array([pikepdf.Name.CalRGB, 1]), "dictionary"),
        (lambda _pdf: pikepdf.Array([pikepdf.Name.ICCBased, pikepdf.Dictionary(N=3)]), "qualified"),
        (
            lambda pdf: pikepdf.Array(
                [pikepdf.Name.ICCBased, pdf.make_stream(b"x", N=3, Range=[0, 2, 0, 1, 0, 1])]
            ),
            "Range",
        ),
        (lambda _pdf: pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1]), "invalid"),
        (
            lambda _pdf: pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 1, 5]),
            "invalid",
        ),
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.Separation, pikepdf.Name.A, pikepdf.Name.DeviceGray]
            ),
            "invalid",
        ),
        (
            lambda _pdf: pikepdf.Array(
                [pikepdf.Name.DeviceN, 5, pikepdf.Name.DeviceGray, pikepdf.Dictionary()]
            ),
            "names",
        ),
        (
            lambda pdf: pikepdf.Array(
                [
                    pikepdf.Name.Separation,
                    pikepdf.Name.A,
                    pikepdf.Name.DeviceGray,
                    pikepdf.Dictionary(FunctionType=4, Domain=[0, 1], Range=[0, 1]),
                ]
            ),
            "stream",
        ),
    ],
)
def test_space_builder_rejects_unqualified_spaces(space: Builder, message: str) -> None:
    with pytest.raises(SpaceError, match=message):
        _named(space)


def test_space_builder_reports_default_spaces_of_another_size(icc_profile: Profile) -> None:
    builder, resources = _builder(
        _pdf(
            b"",
            {
                "/DefaultRGB": _calgray,
                "/DefaultGray": lambda _pdf: pikepdf.Array(
                    [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 0, pikepdf.String(b"\x00")]
                ),
            },
        )
    )

    with pytest.raises(SpaceError, match="same size"):
        builder.device(resources, "DeviceRGB")  # type: ignore[arg-type]
    with pytest.raises(SpaceError):
        builder.device(resources, "DeviceGray")  # type: ignore[arg-type]
    assert builder.device(None, "DeviceGray") == DeviceSpace("DeviceGray")


def test_space_helpers_describe_each_kind() -> None:
    lab = CieSpec("lab", 3, (*_D65, -10.0, 10.0, -20.0, 20.0))
    indexed = IndexedSpace(DeviceSpace("DeviceGray"), 1, b"\x00\xff")
    colorant = ColorantSpace("DeviceN", 2, DeviceSpace("DeviceGray"), None)

    assert lab.clamp((Decimal(150), Decimal(-50), Decimal(50))) == tuple(
        Decimal(item) for item in (100, -10, 20)
    )
    assert [family_name(item) for item in (CieSpace(lab), indexed, colorant)] == [
        "Lab",
        "Indexed",
        "DeviceN",
    ]
    assert [channels(item) for item in (CieSpace(lab), indexed, colorant)] == [3, 1, 2]
    assert initial_components(colorant) == (Decimal(1),) * 2
    assert initial_components(CieSpace(lab)) == (Decimal(0),) * 3
    assert resolve_color(colorant, (Decimal(1), Decimal(1))) is None


def test_screen_and_encode_helpers_cover_device_spaces() -> None:
    table = ScreenTable(InspectionPolicy())
    gray = DeviceSpace("DeviceGray")
    target = ColorValue("DeviceRGB", (Decimal(1), Decimal(0), Decimal(0)))

    assert screen_color(table, gray, (Decimal("0.5"),)) == ColorValue(
        "DeviceGray", (Decimal("0.5"),)
    )
    assert encode_color(table, gray, target) is None
    assert encode_color(table, ColorantSpace("DeviceN", 1, gray, None), target) is None
    assert SCREEN_TOLERANCE > 0


def _invalid_default(_pdf: pikepdf.Pdf) -> object:
    return pikepdf.Array(
        [pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 0, pikepdf.String(b"\x00")]
    )


def test_invalid_default_gray_blocks_the_initial_color() -> None:
    source = _pdf(b"0 0 10 10 re f", {"/DefaultGray": _invalid_default})

    plan = plan_bytes(source, _INVERT)

    assert _codes(plan) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]


def test_invalid_default_rgb_blocks_device_colors_and_setters() -> None:
    source = _pdf(b"0.2 0.4 0.6 rg 0 0 10 10 re f", {"/DefaultRGB": _invalid_default})
    gray = _pdf(b"0.5 g 0 0 10 10 re f", {"/DefaultRGB": _invalid_default})

    assert _codes(plan_bytes(source, _INVERT)) == [RejectionCode.UNSUPPORTED_COLOR_SPACE]
    assert _codes(plan_bytes(gray, SetColor((255, 0, 0)))) == [
        RejectionCode.UNSUPPORTED_COLOR_CHANGE
    ]
    assert _codes(plan_bytes(_pdf(b"", {"/DefaultRGB": _invalid_default}), Invert())) == [
        RejectionCode.AMBIGUOUS_BACKGROUND
    ]
