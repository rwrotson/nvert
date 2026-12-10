import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pikepdf
import pytest
from typer.testing import CliRunner

import nvert.cli.commands.pdf as pdf_commands
import nvert.services.pdf.planner as planner_module
import nvert.services.pdf.publish as publish_module
import nvert.services.pdf.report as report_module
from nvert.cli.app import app
from nvert.services.pdf import (
    ColorOperation,
    DocumentInventory,
    InspectionPolicy,
    TransformPlan,
    TransformPolicy,
    inspect_bytes,
    plan_transform_with_inventory,
)
from nvert.services.pdf.errors import (
    InspectionError,
    PdfError,
    PublicationError,
    RejectionCode,
    VerificationError,
    WriterError,
)
from nvert.services.pdf.inspect import read_input_snapshot

runner = CliRunner()
type PdfFactory = Callable[..., Path]


@pytest.fixture
def sample_pdf(make_pdf: PdfFactory) -> Path:
    return make_pdf(b"0.25 g 0 0 100 100 re f", name="sample.pdf")


def test_root_help_lists_pdf_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("inspect", "background", "invert", "replace", "set"):
        assert command in result.stdout


def test_version_and_authors_are_global_options() -> None:
    assert "nvert" in runner.invoke(app, ["--version"]).stdout
    assert "Igor Lashkov" in runner.invoke(app, ["--authors"]).stdout


@pytest.mark.parametrize(
    ("command", "args", "suffix"),
    [
        ("invert", [], "inverted"),
        ("background", ["--color", "#202020"], "background"),
        ("replace", ["--from", "#808080", "--to", "#303030"], "replaced"),
        ("set", ["--target", "paths", "--color", "#202020"], "set"),
    ],
)
def test_pdf_commands_publish_verified_output(
    sample_pdf: Path, command: str, args: list[str], suffix: str
) -> None:
    result = runner.invoke(app, [command, str(sample_pdf), *args])
    assert result.exit_code == 0, result.output
    output = sample_pdf.with_name(f"sample_{suffix}.pdf")
    assert output.is_file()
    assert output.read_bytes().startswith(sample_pdf.read_bytes())


def test_inspect_reports_inventory_without_writing_output(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["--output-format", "json", "inspect", str(sample_pdf)])
    assert result.exit_code == 0, result.output
    inventory = json.loads(result.stdout)
    assert inventory["page_count"] == 1
    assert inventory["input_sha256"]
    assert list(sample_pdf.parent.glob("sample_*.pdf")) == []


def test_dry_run_does_not_publish_pdf(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["--output-format", "json", "invert", str(sample_pdf), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "planned"
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize("with_report", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        pytest.param((["invert", "--canvas", "preserve"], "complete"), id="changed"),
        pytest.param(
            (["replace", "--from", "#FF0000", "--to", "#00FF00"], "unchanged"),
            id="no-op",
        ),
        pytest.param((["invert", "--canvas", "preserve", "--dry-run"], "planned"), id="dry-run"),
    ],
)
def test_transform_reports_signature_status(
    sample_pdf: Path,
    sign_pdf: Callable[[bytes], bytes],
    case: tuple[list[str], str],
    output_format: str,
    *,
    with_report: bool,
) -> None:
    original = sign_pdf(sample_pdf.read_bytes())
    sample_pdf.write_bytes(original)
    destination = sample_pdf.with_name("out.pdf")
    report = sample_pdf.with_name("report.json")
    operation, status = case
    command, *options = operation
    result = runner.invoke(
        app,
        [
            "--output-format",
            output_format,
            command,
            str(sample_pdf),
            "--output",
            str(destination),
            *options,
            *(["--report", str(report)] if with_report else []),
        ],
    )

    assert result.exit_code == 0, result.output
    if status == "planned":
        assert not destination.exists()
    else:
        published = destination.read_bytes()
        assert published.startswith(original)
        assert (published == original) == (status == "unchanged")
    if output_format == "json":
        payload = json.loads(result.stdout)
        assert payload["status"] == status
        assert payload["signatures_invalidated"] is (status == "complete")
    else:
        message = " ".join(result.stdout.split())
        assert ("signatures no longer cover the output" in message) == (status == "complete")
    if with_report:
        report_payload = json.loads(report.read_text())
        assert report_payload["status"] == status
        assert report_payload["signatures"]["count"] == 1


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
@pytest.mark.parametrize("option", [None, "--password-file", "--cmyk-profile"])
def test_transform_rejects_fifo_without_writer(
    sample_pdf: Path, tmp_path: Path, option: str | None
) -> None:
    fifo = tmp_path / "input.fifo"
    os.mkfifo(fifo)
    args = [str(fifo)] if option is None else [str(sample_pdf), option, str(fifo)]

    result = subprocess.run(  # noqa: S603 - runs the current interpreter with fixed code
        [
            sys.executable,
            "-c",
            "from nvert.main import main; main()",
            "--output-format",
            "json",
            "invert",
            *args,
        ],
        capture_output=True,
        check=False,
        env={**os.environ, "NVERT_LOG__DIR": str(tmp_path)},
        text=True,
        timeout=5,
    )

    assert result.returncode == 6, result.stderr
    assert json.loads(result.stderr)["error"]["code"] == "INPUT_IO"
    assert not list(tmp_path.glob("*_inverted.*"))


@pytest.mark.parametrize("option", ["--password-file", "--cmyk-profile"])
def test_auxiliary_read_failure_is_io_error(sample_pdf: Path, tmp_path: Path, option: str) -> None:
    with patch("nvert.services.pdf.inspect.open_regular_input") as open_input:
        stream = open_input.return_value.__enter__.return_value
        stream.read1.side_effect = OSError(errno.EIO, "read")
        result = runner.invoke(
            app, ["-f", "json", "invert", str(sample_pdf), option, str(tmp_path / "aux")]
        )

    assert result.exit_code == 6, result.output
    assert json.loads(result.stderr)["error"]["code"] == "INPUT_IO"


def test_page_range_publishes_only_selected_page_with_report(tmp_path: Path) -> None:
    source = tmp_path / "two.pdf"
    with pikepdf.new() as pdf:
        for shade in (b"0.2 g", b"0.4 g"):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Contents = pdf.make_stream(shade + b" 0 0 10 10 re f")
        pdf.save(source)
    report = tmp_path / "selection.json"

    result = runner.invoke(
        app,
        [
            "invert",
            str(source),
            "--pages",
            "1,1-1",
            "--canvas",
            "preserve",
            "--report",
            str(report),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["policy"]["pages"] == [1]
    assert payload["pages"] == {"selected": 1, "changed": 1, "skipped": 0, "skipped_pages": []}
    with pikepdf.open(tmp_path / "two_inverted.pdf") as pdf:
        assert b"0.8 g" in pdf.pages[0].Contents.read_bytes()
        assert pdf.pages[1].Contents.read_bytes() == b"0.4 g 0 0 10 10 re f"


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("invert", ["--canvas", "preserve"]),
        ("background", ["--color", "#202020"]),
        ("replace", ["--from", "#666666", "--to", "#202020"]),
        ("set", ["--color", "#202020"]),
    ],
)
def test_page_selection_applies_to_each_color_command(
    tmp_path: Path, command: str, options: list[str]
) -> None:
    source = tmp_path / "pages.pdf"
    with pikepdf.new() as pdf:
        for shade in (b"0.2 g", b"0.4 g"):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Contents = pdf.make_stream(shade + b" 0 0 10 10 re f")
        pdf.save(source)

    result = runner.invoke(app, [command, str(source), *options, "--pages", "2"])

    assert result.exit_code == 0, result.output
    output = source.with_name(f"pages_{command if command != 'invert' else 'inverted'}.pdf")
    if command == "background":
        output = source.with_name("pages_background.pdf")
    elif command == "replace":
        output = source.with_name("pages_replaced.pdf")
    with pikepdf.open(output) as pdf:
        assert pdf.pages[0].Contents.read_bytes() == b"0.2 g 0 0 10 10 re f"
        assert pdf.pages[1].Contents.read_bytes() != b"0.4 g 0 0 10 10 re f"


def test_page_selection_dry_run_reports_selected_count_without_output(tmp_path: Path) -> None:
    source = tmp_path / "two.pdf"
    with pikepdf.new() as pdf:
        for shade in (b"0.2 g", b"0.4 g"):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Contents = pdf.make_stream(shade + b" 0 0 10 10 re f")
        pdf.save(source)
    report = tmp_path / "dry.json"

    result = runner.invoke(
        app,
        ["invert", str(source), "--pages", "2", "--dry-run", "--report", str(report)],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "planned"
    assert payload["pages"] == {"selected": 1, "changed": 1, "skipped": 0, "skipped_pages": []}
    assert not (tmp_path / "two_inverted.pdf").exists()


@pytest.mark.parametrize("pages", ["", "0", "2-1", "1,a", "1-2-3", "3", "1-999999999999999999999"])
def test_invalid_page_range_is_usage_error(sample_pdf: Path, pages: str) -> None:
    result = runner.invoke(app, ["invert", str(sample_pdf), "--pages", pages])
    assert result.exit_code == 2, result.output
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_partial_mode_publishes_verified_pages_and_report(tmp_path: Path) -> None:
    source = tmp_path / "mixed.pdf"
    with pikepdf.new() as pdf:
        for content in (
            b"0.2 g 0 0 10 10 re f",
            b"0.4 g 0 0 10 10 re f 0 0 0 1 k 1 1 1 1 re f",
        ):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Contents = pdf.make_stream(content)
        pdf.save(source)
    report = tmp_path / "partial.json"

    result = runner.invoke(
        app,
        ["-f", "json", "invert", str(source), "--allow-partial", "--report", str(report)],
    )

    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout)["status"] == "partial"
    payload = json.loads(report.read_text())
    assert payload["status"] == "partial"
    assert payload["pages"] == {
        "selected": 2,
        "changed": 1,
        "skipped": 1,
        "skipped_pages": [2],
    }
    assert payload["diagnostics"][0]["disposition"] == "skipped"
    assert payload["diagnostics"][0]["code"] == "MISSING_SOURCE_PROFILE"
    with pikepdf.open(tmp_path / "mixed_inverted.pdf") as pdf:
        assert b"0.8 g" in pdf.pages[0].Contents.read_bytes()
        assert pdf.pages[1].Contents.read_bytes() == (
            b"0.4 g 0 0 10 10 re f 0 0 0 1 k 1 1 1 1 re f"
        )


def test_partial_mode_requires_report(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["invert", str(sample_pdf), "--allow-partial"])
    assert result.exit_code == 2
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_partial_option_with_supported_pages_finishes_complete(
    sample_pdf: Path, tmp_path: Path
) -> None:
    report = tmp_path / "complete.json"
    result = runner.invoke(
        app,
        ["invert", str(sample_pdf), "--allow-partial", "--report", str(report)],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "complete"
    assert payload["policy"]["allow_partial"] is True
    assert payload["pages"]["skipped"] == 0


def test_partial_mode_all_pages_skipped_keeps_input_bytes(
    make_pdf: PdfFactory, tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 10 10 re f", name="unsupported.pdf")
    report = tmp_path / "partial.json"
    result = runner.invoke(
        app,
        ["invert", str(source), "--allow-partial", "--report", str(report)],
    )

    assert result.exit_code == 4, result.output
    assert source.with_name("unsupported_inverted.pdf").read_bytes() == source.read_bytes()
    assert json.loads(report.read_text())["pages"]["skipped_pages"] == [1]


def test_partial_dry_run_reports_skipped_pages_without_publication(
    make_pdf: PdfFactory, tmp_path: Path
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 10 10 re f", name="unsupported.pdf")
    report = tmp_path / "dry.json"
    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "invert",
            str(source),
            "--allow-partial",
            "--dry-run",
            "--report",
            str(report),
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "planned_partial"
    assert json.loads(report.read_text())["status"] == "planned_partial"
    assert not source.with_name("unsupported_inverted.pdf").exists()


def test_partial_mode_rejects_shared_image_without_output(tmp_path: Path) -> None:
    source = tmp_path / "shared.pdf"
    with pikepdf.new() as pdf:
        image = pdf.make_stream(b"\x00")
        image.Type = pikepdf.Name.XObject
        image.Subtype = pikepdf.Name.Image
        image.Width = image.Height = 1
        image.BitsPerComponent = 8
        image.ColorSpace = pikepdf.Name.DeviceGray
        resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
        for _ in range(2):
            page = pdf.add_blank_page(page_size=(10, 10))
            page.obj.Resources = resources
            page.obj.Contents = pdf.make_stream(b"/Im Do")
        pdf.save(source)
    report = tmp_path / "rejected.json"

    result = runner.invoke(
        app,
        [
            "invert",
            str(source),
            "--pages",
            "1",
            "--images",
            "recolor",
            "--allow-partial",
            "--report",
            str(report),
        ],
    )

    assert result.exit_code == 3, result.output
    assert not source.with_name("shared_inverted.pdf").exists()
    payload = json.loads(report.read_text())
    assert payload["status"] == "rejected"
    assert payload["diagnostics"][0]["code"] == "UNSAFE_RESOURCE_ISOLATION"


def _scan(make_pdf: Callable[..., Path], make_image: Callable[..., pikepdf.Stream]) -> Path:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        image = make_image(pdf, b"\xff", width=1, height=1)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))

    return make_pdf(b"q 612 0 0 792 0 0 cm /Im Do Q", resources=resources)


def test_preserved_opaque_scans_are_reported(
    make_pdf: Callable[..., Path], make_image: Callable[..., pikepdf.Stream], tmp_path: Path
) -> None:
    source = _scan(make_pdf, make_image)
    report = tmp_path / "plan.json"

    result = runner.invoke(
        app, ["-f", "json", "invert", str(source), "--dry-run", "--report", str(report)]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["opaque_image_pages"] == [1]
    assert json.loads(report.read_text())["background"] == {
        "canvases": 1,
        "recolored": 0,
        "opaque_image_pages": [1],
    }
    text = runner.invoke(app, ["invert", str(source), "--dry-run"])
    # Rich wraps long lines at the terminal width.
    assert "opaque images keep their colors on page(s) 1" in " ".join(text.stdout.split())


def test_recolored_scans_are_not_reported_as_preserved(
    make_pdf: Callable[..., Path], make_image: Callable[..., pikepdf.Stream]
) -> None:
    source = _scan(make_pdf, make_image)

    result = runner.invoke(
        app, ["-f", "json", "invert", str(source), "--dry-run", "--images", "recolor"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["opaque_image_pages"] == []


def test_json_result_has_verified_hashes(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "dark.pdf"
    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--canvas",
            "preserve",
            "--images",
            "recolor",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "complete"
    assert len(payload["input_sha256"]) == 64
    assert len(payload["output_sha256"]) == 64
    assert payload["images"] == "recolor"


def test_set_text_leaves_path_only_pdf_byte_identical(sample_pdf: Path) -> None:
    result = runner.invoke(
        app, ["-f", "json", "set", str(sample_pdf), "--target", "text", "--color", "#101010"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "unchanged"
    assert sample_pdf.with_name("sample_set.pdf").read_bytes() == sample_pdf.read_bytes()


def test_unreadable_profile_is_io_error(sample_pdf: Path, tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["invert", str(sample_pdf), "--cmyk-profile", str(tmp_path / "missing.icc")],
    )
    assert result.exit_code == 6
    assert "INPUT_IO" in result.stderr


def test_supplied_profile_is_read_for_planning(sample_pdf: Path, tmp_path: Path) -> None:
    profile = tmp_path / "profile.icc"
    profile.write_bytes(b"unused on a gray page")
    result = runner.invoke(app, ["invert", str(sample_pdf), "--cmyk-profile", str(profile)])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(("extra_bytes", "exit_code"), [(0, 0), (1, 3)])
def test_profile_file_size_limit(
    sample_pdf: Path, tmp_path: Path, extra_bytes: int, exit_code: int
) -> None:
    profile = tmp_path / "profile.icc"
    with profile.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024 + extra_bytes)

    result = runner.invoke(
        app, ["-f", "json", "invert", str(sample_pdf), "--cmyk-profile", str(profile), "--dry-run"]
    )

    assert result.exit_code == exit_code, result.output
    if extra_bytes:
        assert json.loads(result.stderr)["error"]["code"] == "RESOURCE_LIMIT"


def test_verbose_inspection_succeeds(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["--verbose", "inspect", str(sample_pdf)])
    assert result.exit_code == 0, result.output


def test_verification_failure_does_not_leave_output(
    sample_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(*_args: object, **_kwargs: object) -> None:
        raise VerificationError("candidate changed protected data", check="document")

    monkeypatch.setattr(pdf_commands, "apply_transform", reject)
    result = runner.invoke(app, ["invert", str(sample_pdf)])
    assert result.exit_code == 5
    assert "PRESERVATION_CHECK_FAILED" in result.stderr
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_missing_cmyk_profile_blocks_requested_paint(make_pdf: PdfFactory) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")
    result = runner.invoke(app, ["invert", str(source)])
    assert result.exit_code == 3
    assert "MISSING_SOURCE_PROFILE" in result.stderr
    assert not source.with_name("cmyk_inverted.pdf").exists()


def test_missing_cmyk_profile_error_hints_at_both_options(make_pdf: PdfFactory) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")

    text = runner.invoke(app, ["invert", str(source)])
    structured = runner.invoke(app, ["-f", "json", "invert", str(source)])

    assert "Hint:" in text.stderr
    assert "--cmyk-conversion formula" in text.stderr
    error = json.loads(structured.stderr)["error"]
    assert error["code"] == "MISSING_SOURCE_PROFILE"
    assert "--cmyk-profile" in error["hint"]


def test_other_errors_have_no_hint(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "out.pdf"
    destination.write_bytes(b"existing")

    result = runner.invoke(app, ["-f", "json", "invert", str(sample_pdf), "-o", str(destination)])

    assert "hint" not in json.loads(result.stderr)["error"]


@pytest.mark.parametrize("command", [["invert"], ["set", "--color", "#ff0000"]])
def test_cmyk_formula_marks_output_as_approximate(
    make_pdf: PdfFactory, tmp_path: Path, command: list[str]
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")
    report = tmp_path / "report.json"
    arguments = [*command, str(source), "--cmyk-conversion", "formula"]

    structured = runner.invoke(app, ["-f", "json", *arguments, "--report", str(report)])
    text = runner.invoke(app, [*arguments, "--overwrite", "-o", str(tmp_path / "text.pdf")])

    assert structured.exit_code == 0, structured.output
    assert json.loads(structured.stdout)["approximate"] is True
    payload = json.loads(report.read_text())
    assert payload["approximate_colors"] is True
    assert payload["policy"]["cmyk_conversion"] == "formula"
    assert text.exit_code == 0, text.output
    # Rich wraps the long temporary path, so compare with collapsed whitespace.
    assert "(approximate CMYK colors)" in " ".join(text.stdout.split())


def test_exact_output_is_not_marked_approximate(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "report.json"

    result = runner.invoke(app, ["-f", "json", "invert", str(sample_pdf), "--report", str(report)])

    assert json.loads(result.stdout)["approximate"] is False
    payload = json.loads(report.read_text())
    assert payload["approximate_colors"] is False
    assert payload["policy"]["cmyk_conversion"] == "profile"


def test_cmyk_profile_and_formula_are_exclusive(sample_pdf: Path, tmp_path: Path) -> None:
    profile = tmp_path / "cmyk.icc"
    profile.write_bytes(b"profile")

    result = runner.invoke(
        app,
        [
            "replace",
            str(sample_pdf),
            "--from",
            "#404040",
            "--to",
            "#ffffff",
            "--cmyk-profile",
            str(profile),
            "--cmyk-conversion",
            "formula",
        ],
    )

    assert result.exit_code == 2
    assert "mutually exclusive" in result.output
    assert not sample_pdf.with_name("sample_replaced.pdf").exists()


def test_existing_output_requires_overwrite(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "out.pdf"
    destination.write_bytes(b"existing")
    rejected = runner.invoke(app, ["invert", str(sample_pdf), "-o", str(destination)])
    assert rejected.exit_code == 2
    assert destination.read_bytes() == b"existing"
    accepted = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--overwrite"]
    )
    assert accepted.exit_code == 0, accepted.output
    assert destination.read_bytes().startswith(sample_pdf.read_bytes())


@pytest.mark.parametrize(
    "color",
    [
        "red",
        "123456",
        "#abc",
        "#1234567",
        "#12 34 ",
        "#12\t34\t",
        "#123456\n",
        "#ZZZZZZ",
        pytest.param("#\uff1112345", id="fullwidth-digit"),
    ],
)
def test_invalid_color_is_usage_error(sample_pdf: Path, color: str) -> None:
    result = runner.invoke(app, ["set", str(sample_pdf), "--color", color])
    assert result.exit_code == 2
    assert "#RRGGBB" in result.output
    assert not sample_pdf.with_name("sample_set.pdf").exists()


@pytest.mark.parametrize("color", ["#a1b2c3", "#A1B2C3"])
def test_hex_color_accepts_either_letter_case(sample_pdf: Path, color: str) -> None:
    result = runner.invoke(app, ["set", str(sample_pdf), "--color", color])
    assert result.exit_code == 0, result.output
    assert sample_pdf.with_name("sample_set.pdf").is_file()


def test_old_implicit_invocation_is_not_accepted(sample_pdf: Path) -> None:
    result = runner.invoke(app, [str(sample_pdf)])
    assert result.exit_code == 2


def test_rejection_has_stable_json_error(tmp_path: Path) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"broken")
    result = runner.invoke(app, ["-f", "json", "invert", str(source)])
    assert result.exit_code == 3
    assert result.stdout == ""
    assert json.loads(result.stderr)["error"]["code"] == "MALFORMED_INPUT"


def test_inspect_writes_versioned_report(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "inventory.json"
    result = runner.invoke(app, ["inspect", str(sample_pdf), "--report", str(report)])
    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["schema_version"] == 10
    assert payload["kind"] == "inspection"
    assert payload["inventory"]["page_count"] == 1
    assert "password" not in report.read_text()


def test_inspect_report_requires_explicit_overwrite(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "inventory.json"
    report.write_text("old report")
    rejected = runner.invoke(app, ["inspect", str(sample_pdf), "--report", str(report)])
    assert rejected.exit_code == 2
    assert report.read_text() == "old report"
    accepted = runner.invoke(
        app, ["inspect", str(sample_pdf), "--report", str(report), "--overwrite"]
    )
    assert accepted.exit_code == 0, accepted.output
    assert json.loads(report.read_text())["kind"] == "inspection"


@pytest.mark.parametrize("options", [[], ["--overwrite"]])
def test_dry_run_writes_plan_report_without_output(
    sample_pdf: Path, tmp_path: Path, options: list[str]
) -> None:
    report = tmp_path / "plan.json"
    if options:
        report.write_text("old report")
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "--dry-run", "--report", str(report), *options]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "planned"
    assert payload["output_sha256"] is None
    assert payload["pages"] == {"selected": 1, "changed": 1, "skipped": 0, "skipped_pages": []}
    assert payload["preservation"]["verified"] is False
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_transform_report_matches_verified_output(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["schema_version"] == 10
    assert payload["status"] == "complete"
    assert payload["input_sha256"] == hashlib.sha256(sample_pdf.read_bytes()).hexdigest()
    assert payload["output_sha256"] == hashlib.sha256(destination.read_bytes()).hexdigest()
    assert payload["preservation"] == {"verified": True, "original_prefix": True}
    assert payload["effective_versions"]["output"]
    assert payload["changed_objects"]
    assert all(item["reasons"] for item in payload["changed_objects"])
    assert "password" not in report.read_text()


def test_existing_report_blocks_pdf_publication(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "existing.json"
    report.write_text("keep")
    result = runner.invoke(app, ["invert", str(sample_pdf), "--report", str(report)])
    assert result.exit_code == 2
    assert report.read_text() == "keep"
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


@pytest.mark.parametrize("alias", ["input", "output"])
def test_report_cannot_alias_pdf(sample_pdf: Path, alias: str) -> None:
    report = sample_pdf if alias == "input" else sample_pdf.with_name("sample_inverted.pdf")
    result = runner.invoke(app, ["invert", str(sample_pdf), "--report", str(report)])
    assert result.exit_code == 2
    assert "OUTPUT_COLLISION" in result.stderr


@pytest.mark.parametrize("options", [[], ["--dry-run", "--overwrite"]])
def test_rejected_plan_reports_blocker(
    make_pdf: PdfFactory, tmp_path: Path, options: list[str]
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")
    report = tmp_path / "reject.json"
    result = runner.invoke(
        app, ["-f", "json", "invert", str(source), "--report", str(report), *options]
    )
    assert result.exit_code == 3, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "rejected"
    assert payload["diagnostics"][0]["code"] == "MISSING_SOURCE_PROFILE"
    assert json.loads(result.stderr)["error"]["code"] == payload["diagnostics"][0]["code"]
    assert payload["output_sha256"] is None
    assert not source.with_name("cmyk_inverted.pdf").exists()


@pytest.mark.parametrize("options", [[], ["--dry-run"]])
def test_static_xfa_background_reports_planning_blocker(
    make_pdf: PdfFactory, tmp_path: Path, options: list[str]
) -> None:
    base = make_pdf(b"", name="base.pdf")
    source, report = tmp_path / "xfa.pdf", tmp_path / "reject.json"
    with pikepdf.open(base) as pdf:
        field = pdf.make_indirect(pikepdf.Dictionary(FT=pikepdf.Name.Tx, T="Name"))
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([field]), XFA="<xdp/>")
        pdf.save(source)

    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "background",
            str(source),
            "--color",
            "#000000",
            "--report",
            str(report),
            *options,
        ],
    )

    assert result.exit_code == 3, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "rejected"
    assert json.loads(result.stderr)["error"]["code"] == "UNSUPPORTED_ANNOTATION_COLOR"
    assert payload["diagnostics"][0]["code"] == "UNSUPPORTED_ANNOTATION_COLOR"
    assert not source.with_name("xfa_background.pdf").exists()


@pytest.mark.parametrize("options", [[], ["--dry-run", "--overwrite"]])
def test_missing_report_directory_preserves_rejected_plan_blocker(
    make_pdf: PdfFactory, tmp_path: Path, options: list[str]
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")
    report = tmp_path / "missing" / "reject.json"

    result = runner.invoke(
        app, ["-f", "json", "invert", str(source), "--report", str(report), *options]
    )

    assert result.exit_code == 3, result.output
    assert not result.stdout
    assert json.loads(result.stderr)["error"]["code"] == "MISSING_SOURCE_PROFILE"
    assert not report.exists()
    assert not source.with_name("cmyk_inverted.pdf").exists()


@pytest.mark.parametrize("options", [[], ["--overwrite"], ["--dry-run", "--overwrite"]])
def test_rejected_plan_preserves_previous_report(
    make_pdf: PdfFactory, tmp_path: Path, options: list[str]
) -> None:
    source = make_pdf(b"0 0 0 1 k 0 0 100 100 re f", name="cmyk.pdf")
    report = tmp_path / "reject.json"
    report.write_bytes(b'{"previous": true}\n')

    result = runner.invoke(
        app, ["-f", "json", "invert", str(source), "--report", str(report), *options]
    )

    assert result.exit_code == 3, result.output
    assert not result.stdout
    assert json.loads(result.stderr)["error"]["code"] == "MISSING_SOURCE_PROFILE"
    assert report.read_bytes() == b'{"previous": true}\n'
    assert not source.with_name("cmyk_inverted.pdf").exists()


@pytest.mark.parametrize(
    ("command", "options"),
    [("inspect", []), ("invert", []), ("invert", ["--pages", "1"])],
)
def test_parser_failure_writes_redacted_report(
    tmp_path: Path, command: str, options: list[str]
) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"%PDF-1.7\nprivate-content-not-a-pdf\n")
    report = tmp_path / "failure.json"

    result = runner.invoke(
        app,
        ["-f", "json", command, str(source), *options, "--report", str(report)],
    )

    assert result.exit_code == 3, result.output
    assert not result.stdout
    assert json.loads(result.stderr)["error"]["code"] == "MALFORMED_INPUT"
    payload = json.loads(report.read_text())
    assert payload["schema_version"] == 10
    assert payload["kind"] == ("inspection" if command == "inspect" else "transform")
    assert payload["status"] == "rejected"
    assert payload["input_sha256"] is None
    assert payload["output_sha256"] is None
    assert payload["pages"]["selected"] is None
    assert payload["diagnostics"][0]["code"] == "MALFORMED_INPUT"
    assert "private-content-not-a-pdf" not in report.read_text()
    assert not source.with_name("broken_inverted.pdf").exists()


@pytest.mark.parametrize("command", ["inspect", "invert"])
def test_missing_report_directory_preserves_early_error(tmp_path: Path, command: str) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"%PDF-1.7\nbroken")
    report = tmp_path / "missing" / "failure.json"

    result = runner.invoke(app, ["-f", "json", command, str(source), "--report", str(report)])

    assert result.exit_code == 3, result.output
    assert not result.stdout
    assert json.loads(result.stderr)["error"]["code"] == "MALFORMED_INPUT"
    assert not report.exists()
    assert not source.with_name("broken_inverted.pdf").exists()


def test_inspection_failure_does_not_replace_existing_report(tmp_path: Path) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"%PDF-1.7\nbroken")
    report = tmp_path / "failure.json"
    report.write_text("existing report")

    result = runner.invoke(app, ["inspect", str(source), "--report", str(report)])

    assert result.exit_code == 2
    assert report.read_text() == "existing report"


@pytest.mark.parametrize("command", ["inspect", "invert"])
def test_early_failure_preserves_overwritten_report(tmp_path: Path, command: str) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"private-content-not-a-pdf")
    report = tmp_path / "failure.json"
    report.write_text("existing report")

    result = runner.invoke(app, [command, str(source), "--report", str(report), "--overwrite"])

    assert result.exit_code == 3
    assert report.read_text() == "existing report"


def test_missing_input_writes_failure_report(tmp_path: Path) -> None:
    source = tmp_path / "missing.pdf"
    report = tmp_path / "failure.json"

    result = runner.invoke(app, ["inspect", str(source), "--report", str(report)])

    assert result.exit_code == 6, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "rejected"
    assert payload["input_sha256"] is None
    assert payload["diagnostics"][0]["code"] == "INPUT_IO"


@pytest.mark.parametrize(("options", "expected_pages"), [([], None), (["--pages", "1"], [1])])
def test_early_worker_failure_report_omits_error_payload(
    sample_pdf: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    expected_pages: list[int] | None,
) -> None:
    def reject(*_args: object, **_kwargs: object) -> None:
        raise InspectionError(RejectionCode.NATIVE_WORKER_FAILED, "private parser payload")

    monkeypatch.setattr(planner_module, "interpret_document", reject)
    report = tmp_path / "failure.json"
    result = runner.invoke(app, ["invert", str(sample_pdf), *options, "--report", str(report)])

    assert result.exit_code == 6
    payload = json.loads(report.read_text())
    assert payload["operation"] == {"name": "invert", "canvas": "invert"}
    assert payload["policy"]["images"] == "skip"
    assert payload["policy"]["pages"] == expected_pages
    assert payload["diagnostics"][0]["code"] == "NATIVE_WORKER_FAILED"
    assert "private parser payload" not in report.read_text()
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_early_failure_report_hashes_supplied_profile(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(*_args: object, **_kwargs: object) -> None:
        raise InspectionError(RejectionCode.NATIVE_WORKER_FAILED, "worker failed")

    monkeypatch.setattr(planner_module, "interpret_document", reject)
    profile = tmp_path / "profile.icc"
    profile.write_bytes(b"private profile bytes")
    report = tmp_path / "failure.json"

    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "--cmyk-profile",
            str(profile),
            "--report",
            str(report),
        ],
    )

    assert result.exit_code == 6
    payload = json.loads(report.read_text())
    assert (
        payload["supplied_cmyk_profile_sha256"] == hashlib.sha256(profile.read_bytes()).hexdigest()
    )
    assert "private profile bytes" not in report.read_text()


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (VerificationError("private candidate bytes", check="paint_contract"), 5),
        (WriterError(RejectionCode.UNSUPPORTED_SERIALIZATION, "private candidate bytes"), 3),
        (PublicationError(RejectionCode.OUTPUT_IO, "private candidate bytes"), 6),
    ],
)
def test_publication_failure_writes_redacted_report(
    sample_pdf: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: PdfError,
    exit_code: int,
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "failure.json"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(report_module, "_apply_transform", fail)
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )

    assert result.exit_code == exit_code
    assert not destination.exists()
    payload = json.loads(report.read_text())
    assert payload["schema_version"] == 10
    assert payload["status"] == "rejected"
    assert payload["output_sha256"] is None
    assert payload["preservation"]["verified"] is False
    assert payload["diagnostics"][0]["code"] == error.code.value
    assert payload["diagnostics"][0]["verification_check"] == (
        "paint_contract" if isinstance(error, VerificationError) else None
    )
    assert "private candidate bytes" not in report.read_text()


def test_published_output_sync_failure_is_explicit_in_cli_and_report(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "failure.json"

    fsync = os.fsync

    def fail_pdf_sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) and not report.exists():
            raise OSError(errno.EIO, "PDF directory sync failed")
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_pdf_sync)
    result = runner.invoke(
        app,
        [
            "--output-format",
            "json",
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
        ],
    )

    assert result.exit_code == 6
    assert destination.read_bytes().startswith(sample_pdf.read_bytes())
    assert json.loads(result.stderr)["error"]["published_path"] == str(destination)
    assert json.loads(result.stderr)["error"]["durability_unconfirmed"] is True
    assert (
        "durability is unconfirmed" in json.loads(report.read_text())["diagnostics"][0]["message"]
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX publication removes a staging hardlink")
@pytest.mark.parametrize("failure", ["standalone", "pdf", "report"])
def test_temporary_unlink_failure_after_link(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    linked_path = report if failure == "report" else destination
    unlink = os.unlink
    failed_name: str | None = None

    def fail_unlink(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None
    ) -> None:
        nonlocal failed_name
        if (
            failed_name is None
            and dir_fd is not None
            and isinstance(path, str)
            and path.endswith(".tmp")
            and linked_path.exists()
        ):
            failed_name = path
            raise OSError(errno.EIO, "temporary unlink failed")
        if failure == "standalone" and path == failed_name and dir_fd is not None:
            raise OSError(errno.EIO, "temporary unlink retry failed")
        unlink(path, dir_fd=dir_fd)

    args = ["--output-format", "json", "invert", str(sample_pdf), "-o", str(destination)]
    if failure != "standalone":
        args.extend(["--report", str(report)])
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", fail_unlink)
        result = runner.invoke(app, args)

    assert failed_name is not None
    assert result.exit_code == 6
    diagnostic = json.loads(result.stderr)["error"]
    assert diagnostic["code"] == "OUTPUT_IO"
    assert "temporary unlink failed" in diagnostic["message"]
    if failure == "standalone":
        assert diagnostic["published_path"] == str(destination)
        assert diagnostic["durability_unconfirmed"] is True
        assert destination.read_bytes().startswith(sample_pdf.read_bytes())
        assert os.path.samefile(destination, tmp_path / failed_name)
    else:
        assert "published_path" not in diagnostic
        assert not destination.exists()
        assert not list(tmp_path.glob(".nvert-*.tmp"))
        if failure == "pdf":
            assert json.loads(report.read_text())["status"] == "rejected"
        else:
            assert not report.exists()


def test_publication_failure_preserves_previous_report(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_text("old report")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise VerificationError("candidate rejected", check="paint_contract")

    monkeypatch.setattr(report_module, "_apply_transform", fail)
    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
    )

    assert result.exit_code == 5
    assert destination.read_bytes() == b"old PDF"
    assert report.read_text() == "old report"


def test_failed_rejection_report_does_not_mask_verifier_error(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "failure.json"

    def fail_transform(*_args: object, **_kwargs: object) -> None:
        raise VerificationError("candidate rejected", check="paint_contract")

    def fail_report(*_args: object, **_kwargs: object) -> None:
        raise PublicationError(RejectionCode.OUTPUT_IO, "report write failed")

    monkeypatch.setattr(report_module, "_apply_transform", fail_transform)
    monkeypatch.setattr(pdf_commands, "write_report", fail_report)
    result = runner.invoke(app, ["invert", str(sample_pdf), "--report", str(report)])

    assert result.exit_code == 5
    assert "PRESERVATION_CHECK_FAILED" in result.output
    assert not report.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_transform_uses_planned_snapshot_after_input_replacement(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dry_run: bool
) -> None:
    original = sample_pdf.read_bytes()
    replacement = tmp_path / "replacement.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.add_blank_page()
        pdf.save(replacement, force_version="1.7")
    replacement_bytes = replacement.read_bytes()

    reads = 0
    inspections = 0

    def count_read(source: Path, policy: InspectionPolicy) -> bytes:
        nonlocal reads
        reads += 1
        return read_input_snapshot(source, policy)

    def count_inspection(source: bytes, policy: InspectionPolicy) -> DocumentInventory:
        nonlocal inspections
        inspections += 1
        return inspect_bytes(source, policy)

    def replace_after_planning(
        source: Path,
        operation: ColorOperation,
        inspection: InspectionPolicy,
        *,
        policy_for_pages: Callable[[int], TransformPolicy],
    ) -> tuple[TransformPlan, DocumentInventory]:
        planned = plan_transform_with_inventory(
            source, operation, inspection, policy_for_pages=policy_for_pages
        )
        replacement.replace(source)
        return planned

    monkeypatch.setattr(planner_module, "read_input_snapshot", count_read)
    monkeypatch.setattr(planner_module, "inspect_bytes", count_inspection)
    monkeypatch.setattr(pdf_commands, "plan_transform_with_inventory", replace_after_planning)
    report = tmp_path / "result.json"
    options = ["--dry-run"] if dry_run else []
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "--pages", "1", "--report", str(report), *options]
    )

    assert result.exit_code == (0 if dry_run else 6), result.output
    assert reads == inspections == 1
    payload = json.loads(report.read_text())
    assert payload["input_sha256"] == hashlib.sha256(original).hexdigest()
    assert payload["effective_versions"]["input"] != "1.7"
    assert payload["policy"]["pages"] == [1]
    assert payload["status"] == ("planned" if dry_run else "rejected")
    if not dry_run:
        assert payload["diagnostics"][0]["code"] == "SOURCE_CHANGED"
        assert "SOURCE_CHANGED" in result.stderr
    assert sample_pdf.read_bytes() == replacement_bytes
    assert not sample_pdf.with_name("sample_inverted.pdf").exists()


def test_transform_reports_input_io_when_planned_input_disappears(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    destination.write_bytes(b"existing")
    report = tmp_path / "result.json"

    def remove_after_planning(
        source: Path,
        operation: ColorOperation,
        inspection: InspectionPolicy,
        *,
        policy_for_pages: Callable[[int], TransformPolicy],
    ) -> tuple[TransformPlan, DocumentInventory]:
        planned = plan_transform_with_inventory(
            source, operation, inspection, policy_for_pages=policy_for_pages
        )
        source.unlink()
        return planned

    monkeypatch.setattr(pdf_commands, "plan_transform_with_inventory", remove_after_planning)
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "--output", str(destination), "--report", str(report)]
    )

    assert result.exit_code == 6, result.output
    assert "INPUT_IO" in result.stderr
    assert json.loads(report.read_text())["diagnostics"][0]["code"] == "INPUT_IO"
    assert destination.read_bytes() == b"existing"


def test_report_failure_removes_new_pdf(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise PublicationError(RejectionCode.OUTPUT_IO, "report write failed")

    monkeypatch.setattr(report_module, "_write_report", fail)
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )
    assert result.exit_code == 6
    assert not destination.exists()
    assert not report.exists()


@pytest.mark.parametrize("windows", [False, True])
def test_report_failure_restores_overwritten_files(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, windows: bool
) -> None:
    monkeypatch.setattr(publish_module, "_WINDOWS", windows or os.name == "nt")
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_text("old report")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise PublicationError(RejectionCode.OUTPUT_IO, "report write failed")

    monkeypatch.setattr(report_module, "_write_report", fail)
    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
    )
    assert result.exit_code == 6
    assert destination.read_bytes() == b"old PDF"
    assert report.read_text() == "old report"
    assert list(tmp_path.glob(".nvert-*.bak")) == []


def test_report_link_collision_keeps_concurrent_report(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    link = os.link

    def race_link(source_name: str, target_name: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        if target_name == report.name:
            report.write_text("concurrent report")
        link(source_name, target_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "link", race_link)
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )

    assert "OUTPUT_EXISTS" in result.stderr
    assert not destination.exists()
    assert report.read_text() == "concurrent report"
    assert not list(tmp_path.glob(".nvert-*.tmp"))


@pytest.mark.parametrize("swap", ["entry", "parent"])
@pytest.mark.parametrize("windows", [False, True])
def test_report_failure_skips_rollback_if_pdf_destination_changed(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str, *, windows: bool
) -> None:
    monkeypatch.setattr(publish_module, "_WINDOWS", windows or os.name == "nt")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "dark.pdf"
    moved_dir = tmp_path / "original-output"
    report = tmp_path / "result.json"

    def race_report(*_args: object, **_kwargs: object) -> None:
        if swap == "parent":
            output_dir.rename(moved_dir)
            output_dir.mkdir()
            destination.write_bytes(b"concurrent PDF")
        else:
            replacement = tmp_path / "concurrent.pdf"
            replacement.write_bytes(b"concurrent PDF")
            replacement.replace(destination)
        raise PublicationError(RejectionCode.OUTPUT_IO, "report write failed")

    monkeypatch.setattr(report_module, "_write_report", race_report)
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )

    assert result.exit_code == 6
    assert "cannot roll back" in result.stderr
    assert destination.read_bytes() == b"concurrent PDF"
    if swap == "parent":
        assert (moved_dir / destination.name).read_bytes().startswith(sample_pdf.read_bytes())
    assert not report.exists()


@pytest.mark.parametrize("fail_restore", [False, True])
def test_report_sync_failure_restores_published_entries(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fail_restore: bool
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.symlink_to("missing.pdf")
    report.symlink_to("missing.json")
    fsync = os.fsync
    replace = os.replace

    def fail_report_sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) and report.is_file():
            raise OSError(errno.EIO, "report directory sync failed")
        fsync(descriptor)

    def replace_unless_restoring_report(
        source_name: str, target_name: str, *, src_dir_fd: int, dst_dir_fd: int
    ) -> None:
        if fail_restore and target_name == report.name and source_name.endswith(".bak"):
            raise OSError(errno.EACCES, "cannot restore report")
        replace(source_name, target_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "fsync", fail_report_sync)
    monkeypatch.setattr(os, "replace", replace_unless_restoring_report)
    result = runner.invoke(
        app,
        [
            "--output-format",
            "json",
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
    )

    assert result.exit_code == 6
    assert destination.readlink() == Path("missing.pdf")
    diagnostic = json.loads(result.stderr)["error"]
    assert "directory sync failed" in diagnostic["message"]
    backups = list(tmp_path.glob(".nvert-*.bak"))
    if fail_restore:
        (backup,) = backups
        assert backup.readlink() == Path("missing.json")
        assert str(backup) in diagnostic["message"]
        assert json.loads(report.read_text())["status"] == "complete"
    else:
        assert not backups
        assert report.readlink() == Path("missing.json")


def test_missing_report_directory_leaves_pdf_unpublished(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "missing" / "result.json"
    result = runner.invoke(
        app, ["invert", str(sample_pdf), "-o", str(destination), "--report", str(report)]
    )
    assert result.exit_code == 6
    assert not destination.exists()


def test_overwrite_replaces_pdf_and_report(sample_pdf: Path, tmp_path: Path) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_text("old report")
    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
    )
    assert result.exit_code == 0, result.output
    assert destination.read_bytes().startswith(sample_pdf.read_bytes())
    assert json.loads(report.read_text())["status"] == "complete"
    assert list(tmp_path.glob(".nvert-*.bak")) == []


@pytest.mark.parametrize(
    "retained_contents", [{b"old report"}, {b"old PDF"}, {b"old report", b"old PDF"}]
)
def test_backup_cleanup_failure_reports_published_files(
    sample_pdf: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retained_contents: set[bytes],
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_bytes(b"old report")
    unlink = os.unlink
    attempted: set[bytes] = set()

    def unlink_backup(name: str | Path, *, dir_fd: int | None = None) -> None:
        if Path(name).suffix == ".bak":
            contents = (tmp_path / name).read_bytes()
            attempted.add(contents)
            if contents in retained_contents:
                raise OSError(errno.EIO, "cannot unlink backup")
        unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink_backup)
    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 6
    diagnostic = json.loads(result.stderr)["error"]
    assert diagnostic["code"] == "OUTPUT_IO"
    assert "durability_unconfirmed" not in diagnostic
    assert diagnostic["published_paths"] == [str(destination), str(report)]
    backups = set(tmp_path.glob(".nvert-*.bak"))
    assert set(diagnostic["retained_backup_paths"]) == {str(path) for path in backups}
    for path in (destination, report, *backups):
        assert str(path) in diagnostic["message"]
    assert attempted == {b"old report", b"old PDF"}
    assert {path.read_bytes() for path in backups} == retained_contents
    published_pdf = destination.read_bytes()
    assert published_pdf.startswith(sample_pdf.read_bytes())
    payload = json.loads(report.read_bytes())
    assert payload["status"] == "complete"
    assert payload["output_sha256"] == hashlib.sha256(published_pdf).hexdigest()


def test_backup_cleanup_failure_preserves_primary_diagnostic(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_bytes(b"old report")
    replace = publish_module._PublicationDirectory.replace
    unlink = os.unlink

    def replace_output(
        directory: publish_module._PublicationDirectory, source: str, target: str
    ) -> None:
        if target == report.name:
            raise PublicationError(RejectionCode.OUTPUT_CHANGED, "report destination changed")
        replace(directory, source, target)

    def unlink_backup(name: str | Path, *, dir_fd: int | None = None) -> None:
        if Path(name).suffix == ".bak":
            raise OSError(errno.EIO, "cannot unlink backup")
        unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(publish_module._PublicationDirectory, "replace", replace_output)
    monkeypatch.setattr(os, "unlink", unlink_backup)
    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 6
    assert json.loads(result.stderr)["error"] == {
        "code": "OUTPUT_CHANGED",
        "message": "report destination changed",
    }
    assert destination.read_bytes() == b"old PDF"
    assert report.read_bytes() == b"old report"
    (backup,) = tmp_path.glob(".nvert-*.bak")
    assert backup.read_bytes() == b"old report"


def test_publication_locks_contend_across_processes(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    other_pdf = tmp_path / "other.pdf"
    other_report = tmp_path / "other.json"
    original_write = report_module._write_report

    def run_cli(command: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - runs the current interpreter and local CLI
            [
                sys.executable,
                "-c",
                "from nvert.main import main; main()",
                "-f",
                "json",
                command,
                str(sample_pdf),
                "--overwrite",
                *args,
            ],
            capture_output=True,
            env={**os.environ, "NVERT_LOG__DIR": str(tmp_path)},
            text=True,
            timeout=10,
            check=False,
        )

    def contend_before_report(
        entry: publish_module._PublicationEntry,
        payload: dict[str, object],
        source: Path,
        output: Path | None,
        *,
        overwrite: bool,
    ) -> None:
        assert destination.is_file()
        assert not report.exists()
        for result in (
            run_cli("invert", "-o", str(destination), "--report", str(other_report)),
            run_cli("invert", "-o", str(other_pdf), "--report", str(report)),
            run_cli("invert", "-o", str(destination)),
            run_cli("inspect", "--report", str(report)),
        ):
            assert result.returncode == 6, result.stderr
            assert json.loads(result.stderr)["error"]["code"] == "OUTPUT_CHANGED"
        assert not other_pdf.exists()
        assert not other_report.exists()
        result = run_cli("invert", "-o", str(other_pdf), "--report", str(other_report))
        assert result.returncode == 0, result.stderr
        original_write(entry, payload, source, output, overwrite=overwrite)

    monkeypatch.setattr(report_module, "_write_report", contend_before_report)
    paths = ["-o", str(destination), "--report", str(report)]
    winner = runner.invoke(app, ["invert", str(sample_pdf), *paths], catch_exceptions=False)
    assert winner.exit_code == 0, winner.output
    expected_hash = json.loads(report.read_text())["output_sha256"]
    assert expected_hash == hashlib.sha256(destination.read_bytes()).hexdigest()

    lock_files = set(tmp_path.glob(".nvert-lock-*.sqlite3"))
    assert len(lock_files) == 4
    retry = run_cli("set", "--target", "paths", "--color", "#202020", *paths)
    assert retry.returncode == 0, retry.stderr
    actual_hash = hashlib.sha256(destination.read_bytes()).hexdigest()
    assert actual_hash != expected_hash
    assert json.loads(report.read_text())["output_sha256"] == actual_hash
    assert set(tmp_path.glob(".nvert-lock-*.sqlite3")) == lock_files


@pytest.mark.parametrize(
    ("command", "args", "expected"),
    [
        (
            "background",
            ["--color", "#123ABC"],
            {"name": "background", "color": "#123ABC"},
        ),
        (
            "replace",
            ["--from", "#123ABC", "--to", "#CBA321", "--tolerance", "2"],
            {"name": "replace", "from": "#123ABC", "to": "#CBA321", "tolerance": 2},
        ),
        ("set", ["--color", "#102030"], {"name": "set", "color": "#102030"}),
    ],
)
def test_report_records_requested_operation(
    sample_pdf: Path, tmp_path: Path, command: str, args: list[str], expected: dict[str, object]
) -> None:
    report = tmp_path / "operation.json"
    result = runner.invoke(
        app, [command, str(sample_pdf), *args, "--dry-run", "--report", str(report)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(report.read_text())["operation"] == expected


def test_noop_report_has_no_changed_objects(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "noop.json"
    result = runner.invoke(
        app,
        ["set", str(sample_pdf), "--target", "text", "--color", "#102030", "--report", str(report)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(report.read_text())
    assert payload["status"] == "unchanged"
    assert payload["changed_objects"] == []
    assert payload["output_sha256"] == payload["input_sha256"]


def test_report_records_supplied_profile_hash(sample_pdf: Path, tmp_path: Path) -> None:
    profile = tmp_path / "profile.icc"
    profile.write_bytes(b"unused CMYK profile bytes")
    report = tmp_path / "profile.json"
    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "--cmyk-profile",
            str(profile),
            "--dry-run",
            "--report",
            str(report),
        ],
    )
    assert result.exit_code == 0, result.output
    assert (
        json.loads(report.read_text())["supplied_cmyk_profile_sha256"]
        == hashlib.sha256(profile.read_bytes()).hexdigest()
    )


def test_report_hardlink_to_input_is_rejected(sample_pdf: Path, tmp_path: Path) -> None:
    report = tmp_path / "alias.json"
    report.hardlink_to(sample_pdf)
    result = runner.invoke(app, ["invert", str(sample_pdf), "--report", str(report)])
    assert result.exit_code == 2
    assert "OUTPUT_COLLISION" in result.stderr


def test_backup_failure_preserves_existing_outputs(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "dark.pdf"
    report = tmp_path / "result.json"
    destination.write_bytes(b"old PDF")
    report.write_text("old report")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("hard links unavailable")

    monkeypatch.setattr(os, "link", fail)
    result = runner.invoke(
        app,
        [
            "invert",
            str(sample_pdf),
            "-o",
            str(destination),
            "--report",
            str(report),
            "--overwrite",
        ],
    )
    assert result.exit_code == 6
    assert destination.read_bytes() == b"old PDF"
    assert report.read_text() == "old report"
