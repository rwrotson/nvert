import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.text import Text

from nvert.main import CONFIG_ERROR_EXIT_CODE, main


def test_main_calls_startup_sequence() -> None:
    with (
        patch("nvert.main.setup_logging") as mock_logging,
        patch("nvert.main.get_console") as mock_console,
        patch("nvert.main.app") as mock_app,
    ):
        main()
        mock_logging.assert_called_once()
        mock_console.assert_called_once()
        mock_app.assert_called_once()


def test_no_app_variables_leak_into_tests() -> None:
    assert not [
        name for name in os.environ if name.startswith("NVERT_") and name != "NVERT_NATIVE_PREFIX"
    ]


def test_main_rejects_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NVERT_LOG__LEVEL", "LOUD")
    with patch("nvert.main.app") as mock_app, pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == CONFIG_ERROR_EXIT_CODE
    assert "log.level" in capsys.readouterr().err
    mock_app.assert_not_called()


@pytest.mark.parametrize("logs_dir_unavailable", [True, False], ids=["mkdir", "open"])
def test_main_keeps_stdout_usable_when_file_logging_fails(
    tmp_path: Path, make_pdf: Callable[..., Path], *, logs_dir_unavailable: bool
) -> None:
    log_dir = tmp_path / "logs"
    if logs_dir_unavailable:
        log_dir.write_text("blocks directory creation")
        args = ["--help"]
    else:
        (log_dir / "nvert.log").mkdir(parents=True)
        args = ["--output-format", "json", "inspect", str(make_pdf())]

    result = subprocess.run(  # noqa: S603 - runs the current interpreter with fixed code
        [sys.executable, "-c", "from nvert.main import main; main()", *args],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "NVERT_LOG__DIR": str(log_dir),
            "NVERT_LOG__LEVEL": "ERROR",
            "NVERT_LOG__CONSOLE_LEVEL": "ERROR",
            "NVERT_LOG__FORMAT": "json",
        },
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, result.stderr
    warning = json.loads(result.stderr)
    assert warning["level"] == "warning"
    assert "File logging unavailable" in warning["event"]
    if logs_dir_unavailable:
        help_text = Text.from_ansi(result.stdout).plain
        assert "--help" in help_text
        assert "File logging unavailable" not in help_text
    else:
        assert json.loads(result.stdout)["page_count"] == 1
