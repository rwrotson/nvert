import json
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

import nvert.cli.commands.v2 as v2_commands
from nvert.cli.app import app
from nvert.services.pdf_v2.errors import VerificationError

runner = CliRunner()
type PdfFactory = Callable[..., Path]


@pytest.fixture
def sample_pdf(make_pdf: PdfFactory) -> Path:
    return make_pdf(b"0.25 g 0 0 100 100 re f", name="sample.pdf")


def test_root_help_lists_v2_commands() -> None:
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
def test_v2_commands_publish_verified_output(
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


def test_verbose_inspection_succeeds(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["--verbose", "inspect", str(sample_pdf)])
    assert result.exit_code == 0, result.output


def test_verification_failure_does_not_leave_output(
    sample_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(*_args: object, **_kwargs: object) -> None:
        raise VerificationError("candidate changed protected data", check="document")

    monkeypatch.setattr(v2_commands, "apply_transform", reject)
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


def test_invalid_color_is_usage_error(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["set", str(sample_pdf), "--color", "red"])
    assert result.exit_code == 2
    assert "#RRGGBB" in result.output


def test_invalid_hex_digits_are_usage_error(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["set", str(sample_pdf), "--color", "#ZZZZZZ"])
    assert result.exit_code == 2
    assert "#RRGGBB" in result.output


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
