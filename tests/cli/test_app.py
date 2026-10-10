import json
import os
import subprocess
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import pikepdf
import pytest
from rich.console import Console
from typer.testing import CliRunner

import nvert.cli.context as context_module
from nvert.cli.app import app
from nvert.services.invert import default_output_path

runner = CliRunner()

type PdfFactory = Callable[..., Path]


@pytest.fixture
def sample_pdf(make_pdf: PdfFactory) -> Path:
    return make_pdf(b"0.5 g", name="sample.pdf")


def test_version_output_contains_app_name() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "nvert" in result.output
    assert "pikepdf" in result.output


@pytest.mark.parametrize("flag", ["--authors", "-A"])
def test_authors_flag_shows_author_name(flag: str) -> None:
    result = runner.invoke(app, [flag])
    assert result.exit_code == 0
    assert "Igor Lashkov" in result.output


def test_help_describes_command() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Invert document colors" in result.output


def test_invert_writes_explicit_output(sample_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    result = runner.invoke(app, [str(sample_pdf), "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert out.is_file()
    assert "Saved:" in result.stdout


def test_invert_writes_default_output(sample_pdf: Path) -> None:
    result = runner.invoke(app, [str(sample_pdf)])
    assert result.exit_code == 0, result.output
    assert default_output_path(sample_pdf).is_file()


@pytest.mark.parametrize("mode", ["skip", "decode", "pixels"])
def test_images_option_accepts_every_mode(sample_pdf: Path, mode: str) -> None:
    result = runner.invoke(app, [str(sample_pdf), "--images", mode])
    assert result.exit_code == 0, result.output


def test_images_option_rejects_unknown_mode(sample_pdf: Path) -> None:
    result = runner.invoke(app, [str(sample_pdf), "--images", "blur"])
    assert result.exit_code == 2


def test_images_default_is_decode(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["-f", "json", str(sample_pdf)])
    assert json.loads(result.stdout)["images"] == "decode"


def test_output_format_json_produces_valid_json(sample_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    result = runner.invoke(
        app, ["--output-format", "json", str(sample_pdf), "-o", str(out), "-i", "pixels"]
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "source": str(sample_pdf),
        "output": str(out),
        "images": "pixels",
    }


def test_invert_uses_console_at_invocation(
    sample_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = StringIO()
    console = Console(file=output, force_terminal=False, width=1000)
    monkeypatch.setattr(context_module, "get_console", lambda: console)

    result = runner.invoke(app, [str(sample_pdf)])

    assert result.exit_code == 0
    assert "Saved:" in output.getvalue()


@pytest.mark.parametrize("flag", ["--verbose", "-V"])
def test_verbose_flag_exits_zero(sample_pdf: Path, flag: str) -> None:
    result = runner.invoke(app, [flag, str(sample_pdf)])
    assert result.exit_code == 0


def test_missing_argument_is_usage_error() -> None:
    result = runner.invoke(app, [])
    assert result.exit_code == 2


def test_missing_file_exits_with_one(tmp_path: Path) -> None:
    result = runner.invoke(app, [str(tmp_path / "nonexistent.pdf")])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Error: file not found:")


def test_unsupported_format_exits_with_two(tmp_path: Path) -> None:
    fake = tmp_path / "doc.docx"
    fake.write_bytes(b"not a real docx")
    result = runner.invoke(app, [str(fake)])
    assert result.exit_code == 2
    assert "unsupported format '.docx'" in result.stderr


def test_corrupt_pdf_reports_json_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"garbage")
    result = runner.invoke(app, ["-f", "json", str(bad)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert json.loads(result.stderr)["error"]["type"] == "DocumentError"


def test_output_format_invalid_value_fails(sample_pdf: Path) -> None:
    result = runner.invoke(app, ["--output-format", "xml", str(sample_pdf)])
    assert result.exit_code != 0


def test_text_output_preserves_rich_markup_in_paths(make_pdf: PdfFactory) -> None:
    source = make_pdf(name="[bold]x.pdf")
    result = runner.invoke(app, [str(source)])
    assert result.exit_code == 0
    assert "[bold]x_inverted.pdf" in result.stdout.replace("\n", "")


def test_json_stdout_stays_clean_with_verbose_logging(sample_pdf: Path, tmp_path: Path) -> None:
    env = {**os.environ, "NVERT_LOG__DIR": str(tmp_path / "logs")}
    result = subprocess.run(  # noqa: S603 - fixed interpreter and a test-created path
        [
            sys.executable,
            "-c",
            "from nvert.main import main; main()",
            "--verbose",
            "--output-format",
            "json",
            str(sample_pdf),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["source"] == str(sample_pdf)
    assert "document inverted" in result.stderr
    with pikepdf.open(default_output_path(sample_pdf)) as pdf:
        assert len(pdf.pages) == 1
