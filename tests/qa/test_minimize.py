import json
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, call, sentinel

import pikepdf
import pytest

from nvert_qa import minimize as minimizer
from nvert_qa.corpus.store import ObjectStore
from nvert_qa.minimize import (
    _tier,
    content_units,
    ddmin,
    extract_page,
    failure_predicate,
    minimize,
    with_units,
    write_minimized,
)
from nvert_qa.oracle import TierResult

SEEDED = b"0.5 g"


def _document(pages: list[bytes]) -> bytes:
    pdf = pikepdf.new()
    for content in pages:
        pdf.add_blank_page(page_size=(200, 200))
        pdf.pages[-1].obj.Contents = pdf.make_stream(content)
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _content(data: bytes) -> bytes:
    with pikepdf.open(BytesIO(data)) as pdf:
        return bytes(pdf.pages[0].obj.Contents.read_bytes())


def _has_seed(data: bytes) -> bool:
    return SEEDED in _content(data)


def test_units_group_top_level_blocks() -> None:
    data = _document([b"q 1 0 0 rg q 0 0 5 5 re f Q Q BT /F1 9 Tf ET 0 g 0 0 1 1 re f"])
    units = content_units(data)
    assert [len(unit) for unit in units] == [7, 3, 1, 1, 1]
    assert _content(with_units(data, units[:1])).split() == b"q 1 0 0 rg q 0 0 5 5 re f Q Q".split()


def test_ddmin_finds_single_cause_and_honors_deadline() -> None:
    assert ddmin(9, lambda indices: 6 in indices, float("inf")) == ((6,), False)
    assert ddmin(9, lambda indices: {2, 7} <= set(indices), float("inf")) == ((2, 7), False)
    kept, timed_out = ddmin(9, lambda indices: True, 0)
    assert timed_out
    assert len(kept) == 9


def test_seeded_failure_reduces_to_one_page_and_unit(tmp_path: Path) -> None:
    filler = b"q 1 0 0 rg 0 0 10 10 re f Q 0 0 1 RG 0 0 m 5 5 l S "
    data = _document([filler, filler + b"q " + SEEDED + b" 1 1 5 5 re f Q " + filler, filler])
    result = minimize(data, 1, _has_seed)
    assert result.reproduced
    assert result.units_after == 1 < result.units_before
    assert _content(result.data).split() == b"q 0.5 g 1 1 5 5 re f Q".split()
    with pikepdf.open(BytesIO(result.data)) as pdf:
        assert len(pdf.pages) == 1
    folder = write_minimized(
        tmp_path, "a" * 64, 1, result, check="noop", tier="T0", engine="pdfium", dpi=72
    )
    report = json.loads((folder / "report.json").read_bytes())
    assert report["status"] == "MINIMIZED"
    assert report["units_after"] == 1
    assert "engine_inventory" in report["inventory"]
    assert (folder / "page.pdf").read_bytes() == result.data


def test_unreproduced_failure_is_reported() -> None:
    data = _document([b"0 0 5 5 re f", b"0 0 5 5 re f"])
    result = minimize(data, 0, _has_seed)
    assert not result.reproduced
    assert result.units_after == 0


def test_rendered_identity_failure_minimizes(make_pdf: Callable[..., Path]) -> None:
    def mutate(data: bytes) -> bytes:
        with pikepdf.open(BytesIO(data)) as pdf:
            content = pdf.pages[0].obj.Contents.read_bytes()
            pdf.pages[0].obj.Contents = pdf.make_stream(
                content.replace(b"1 0 0 rg", b"0.99608 0 0 rg")
            )
            output = BytesIO()
            pdf.save(output)
            return output.getvalue()

    source = make_pdf(
        b"0 0 1 rg 10 10 20 20 re f q 1 0 0 rg 50 50 20 20 re f Q 0 1 0 rg 90 90 20 20 re f"
    ).read_bytes()
    result = minimize(
        source,
        0,
        lambda data: _tier("T0", data, mutate(data), 72, ("pdfium",)),
        deadline_seconds=60,
    )
    assert result.reproduced
    assert _content(result.data).split() == b"q 1 0 0 rg 50 50 20 20 re f Q".split()


def test_publication_predicate_does_not_fail_on_clean_page(
    tmp_path: Path, make_pdf: Callable[..., Path]
) -> None:
    source = make_pdf(b"1 0 0 rg 10 10 20 20 re f")
    digest, _ = ObjectStore(tmp_path).import_file(source)
    predicate = failure_predicate("comment", "T0", "pdfium", 72)
    assert not predicate(extract_page(source.read_bytes(), 0))
    assert digest


@pytest.mark.parametrize(
    ("flags", "engines", "policies"),
    [
        ([], ("pdfium", "mupdf"), {"images": "skip", "cmyk_conversion": "profile"}),
        (
            [
                "--engine-pair",
                "poppler,pdfjs",
                "--images",
                "recolor",
                "--cmyk-conversion",
                "formula",
            ],
            ("poppler", "pdfjs"),
            {"images": "recolor", "cmyk_conversion": "formula"},
        ),
    ],
)
def test_cli_replays_t3_engine_pair_and_inversion_policies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    engines: tuple[str, str],
    policies: dict[str, str],
) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(_document([b"0 g 0 0 20 20 re f"]))
    digest, _ = ObjectStore(tmp_path).import_file(source)
    publish = Mock(return_value=source)
    render = Mock(
        side_effect=(
            sentinel.first_before,
            sentinel.first_after,
            sentinel.second_before,
            sentinel.second_after,
        )
    )
    drift = Mock(return_value=TierResult("T3", "PASS"))
    monkeypatch.setattr(minimizer, "publish_check", publish)
    monkeypatch.setattr(minimizer, "render_isolated", render)
    monkeypatch.setattr(minimizer, "drift_tier", drift)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "corpus-minimize",
            digest,
            "0",
            "--corpus-dir",
            str(tmp_path),
            "--check",
            "invert",
            "--tier",
            "T3",
            *flags,
        ],
    )

    minimizer.main()

    assert publish.call_args.kwargs == policies
    assert [entry.args[1:] for entry in render.call_args_list] == [
        (engine, 0, 72) for engine in engines for _ in range(2)
    ]
    assert drift.call_args_list == [
        call(
            sentinel.first_before,
            sentinel.first_after,
            sentinel.second_before,
            sentinel.second_after,
        )
    ]
    report_path = tmp_path / "minimized" / f"{digest}-p0" / "report.json"
    report = json.loads(report_path.read_bytes())
    assert report["engine"] == "+".join(engines)
    assert {key: report[key] for key in policies} == policies


@pytest.mark.parametrize(
    ("tier", "pair", "message"),
    [
        ("T0", ("pdfium", "mupdf"), "requires tier T3"),
        ("T3", ("pdfium",), "requires two distinct supported engines"),
        ("T3", ("pdfium", "pdfium"), "requires two distinct supported engines"),
        ("T3", ("pdfium", "unknown"), "requires two distinct supported engines"),
    ],
)
def test_invalid_engine_pair_is_rejected(tier: str, pair: tuple[str, ...], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        failure_predicate("invert", tier, "pdfium", 72, engine_pair=pair)


def test_t2_reproduces_only_on_simple_pages(make_pdf: Callable[..., Path]) -> None:
    simple = make_pdf(b"0 0 1 rg 10 10 20 20 re f", name="simple.pdf").read_bytes()

    def image(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        sample = pikepdf.Stream(pdf, b"\x40" * 4)
        sample.Type, sample.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        sample.Width, sample.Height, sample.BitsPerComponent = 2, 2, 8
        sample.ColorSpace = pikepdf.Name.DeviceGray
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=sample))

    with_image = make_pdf(
        b"q 50 0 0 50 0 0 cm /Im Do Q 0 0 1 rg 100 100 20 20 re f",
        name="image.pdf",
        resources=image,
    ).read_bytes()

    # An unchanged output is never the inversion, so a strict T2 comparison fails.
    assert _tier("T2", simple, simple, 72, ("pdfium",))
    assert not _tier("T2", with_image, with_image, 72, ("pdfium",))
