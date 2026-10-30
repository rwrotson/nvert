import os
from pathlib import Path

import pytest

from nvert.services.pdf import report
from nvert.services.pdf.errors import PublicationError, RejectionCode


@pytest.fixture
def existing(tmp_path: Path) -> Path:
    path = tmp_path / "output.pdf"
    path.write_bytes(b"previous")
    return path


def test_backup_skips_a_missing_destination(tmp_path: Path) -> None:
    assert report._backup(tmp_path / "missing.pdf") is None


def test_backup_retries_a_colliding_name(existing: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_link = os.link
    attempts: list[Path] = []

    def link(source: Path, backup: Path, *, follow_symlinks: bool) -> None:
        attempts.append(backup)
        if len(attempts) == 1:
            raise FileExistsError
        real_link(source, backup, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", link)
    backup = report._backup(existing)
    assert backup == attempts[1]
    assert backup.read_bytes() == b"previous"


def test_backup_gives_up_after_repeated_collisions(
    existing: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(_source: Path, _backup: Path, *, follow_symlinks: bool) -> None:
        raise FileExistsError

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(PublicationError, match="cannot allocate output backup") as caught:
        report._backup(existing)
    assert caught.value.code == RejectionCode.OUTPUT_IO


def test_backup_reports_link_failure(existing: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def link(_source: Path, _backup: Path, *, follow_symlinks: bool) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(PublicationError, match="cannot back up existing output"):
        report._backup(existing)


def test_restore_reports_replace_failure(
    existing: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace(_source: Path, _destination: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PublicationError, match="cannot restore output") as caught:
        report._restore(existing, tmp_path / "backup.bak")
    assert caught.value.code == RejectionCode.OUTPUT_IO
