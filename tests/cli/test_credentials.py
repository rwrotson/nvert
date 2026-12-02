import getpass
import json
import sys
from pathlib import Path

import pikepdf
import pytest
from typer import BadParameter
from typer.testing import CliRunner

from nvert.cli import credentials
from nvert.cli.app import app

runner = CliRunner()
_PASSWORD = "reader-secret-value"


@pytest.fixture
def encrypted_pdf(tmp_path: Path) -> Path:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(50, 50))
    page.obj.Contents = pdf.make_stream(b"0.25 g 0 0 20 20 re f\n")
    source = tmp_path / "locked.pdf"
    pdf.save(source, encryption=pikepdf.Encryption(owner="owner-secret", user=_PASSWORD, R=6))
    return source


def test_inspect_reads_password_file_without_disclosing_credential(
    encrypted_pdf: Path, tmp_path: Path
) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_text(_PASSWORD + "\r\n")
    report = tmp_path / "inventory.json"
    result = runner.invoke(
        app,
        [
            "-f",
            "json",
            "inspect",
            str(encrypted_pdf),
            "--password-file",
            str(password_file),
            "--report",
            str(report),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["encryption"]["method"] == "AESV3"
    assert json.loads(report.read_text())["inventory"]["encryption"]["method"] == "AESV3"
    assert _PASSWORD not in result.output
    assert _PASSWORD not in report.read_text()


def test_prompt_source_passes_password_to_inspector(
    encrypted_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "_prompt_password", lambda: _PASSWORD)
    result = runner.invoke(app, ["-f", "json", "inspect", str(encrypted_pdf), "--password-prompt"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["encryption"]["method"] == "AESV3"


def test_password_protected_transform_rejects_without_output(
    encrypted_pdf: Path, tmp_path: Path
) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_text(_PASSWORD + "\n")
    report = tmp_path / "rejected.json"
    result = runner.invoke(
        app,
        [
            "invert",
            str(encrypted_pdf),
            "--password-file",
            str(password_file),
            "--report",
            str(report),
        ],
    )
    assert result.exit_code == 3
    assert "UNSUPPORTED_ENCRYPTION" in result.stderr
    assert _PASSWORD not in result.output
    assert _PASSWORD not in report.read_text()
    assert not encrypted_pdf.with_name("locked_inverted.pdf").exists()


def test_password_sources_are_mutually_exclusive(encrypted_pdf: Path, tmp_path: Path) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_text(_PASSWORD)
    result = runner.invoke(
        app,
        [
            "inspect",
            str(encrypted_pdf),
            "--password-file",
            str(password_file),
            "--password-prompt",
        ],
    )
    assert result.exit_code == 2
    assert _PASSWORD not in result.output


def test_password_file_accepts_exact_byte_limit(tmp_path: Path) -> None:
    password_file = tmp_path / "password.txt"
    password = "é" * 2047
    password_file.write_bytes(password.encode("utf-8") + b"\r\n")

    assert credentials.load_pdf_password(password_file, prompt=False) == password


@pytest.mark.parametrize(
    ("data", "diagnostic"),
    [
        (b"x" * 4097, "password file exceeds 4096 bytes"),
        (b"\xff\xfe", "password file must contain UTF-8 text"),
    ],
)
def test_invalid_password_file_is_rejected(
    encrypted_pdf: Path, tmp_path: Path, data: bytes, diagnostic: str
) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_bytes(data)
    result = runner.invoke(
        app, ["inspect", str(encrypted_pdf), "--password-file", str(password_file)]
    )
    assert result.exit_code == 2
    assert diagnostic in result.stderr
    assert not encrypted_pdf.with_name("locked_inverted.pdf").exists()


def test_missing_password_file_is_io_error(encrypted_pdf: Path, tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["inspect", str(encrypted_pdf), "--password-file", str(tmp_path / "missing.txt")]
    )
    assert result.exit_code == 6
    assert "INPUT_IO" in result.stderr


def test_wrong_password_is_rejected_without_echo(encrypted_pdf: Path, tmp_path: Path) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_text("wrong-secret")
    result = runner.invoke(
        app, ["inspect", str(encrypted_pdf), "--password-file", str(password_file)]
    )
    assert result.exit_code == 3
    assert "wrong-secret" not in result.output


def test_prompt_requires_terminal(encrypted_pdf: Path) -> None:
    result = runner.invoke(app, ["inspect", str(encrypted_pdf), "--password-prompt"])
    assert result.exit_code == 2
    assert "interactive terminal" in result.output


class _Terminal:
    def isatty(self) -> bool:
        return True


def test_prompt_reads_password_from_interactive_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: _PASSWORD)
    assert credentials.load_pdf_password(None, prompt=True) == _PASSWORD


def test_prompt_reports_unreadable_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr(getpass, "getpass", fail)
    with pytest.raises(BadParameter, match="cannot read password from terminal"):
        credentials.load_pdf_password(None, prompt=True)
