import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from nvert.services.pdf import publish
from nvert.services.pdf.errors import PublicationError, RejectionCode
from nvert.services.pdf.publish import _PublicationDirectory, _PublicationEntry, _published_identity


@pytest.fixture
def entry(tmp_path: Path) -> Iterator[_PublicationEntry]:
    entry = _PublicationEntry(tmp_path / "output.pdf", track_rollback=True)
    try:
        yield entry
    finally:
        entry.close()


def _prepare(entry: _PublicationEntry) -> None:
    directory = _PublicationDirectory.open(entry.path.parent)
    try:
        entry.prepare(directory, overwrite=True)
    finally:
        directory.close()


def test_backup_skips_a_missing_destination(entry: _PublicationEntry) -> None:
    _prepare(entry)
    assert entry.backup is None


def test_backup_retries_a_colliding_name(
    entry: _PublicationEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry.path.write_bytes(b"previous")
    real_link = os.link
    attempts: list[str] = []

    def link(
        source: str, backup: str, *, src_dir_fd: int, dst_dir_fd: int, follow_symlinks: bool
    ) -> None:
        attempts.append(backup)
        if len(attempts) == 1:
            raise FileExistsError
        real_link(
            source,
            backup,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(os, "link", link)
    _prepare(entry)
    assert entry.backup == attempts[1]
    assert entry.path.with_name(attempts[1]).read_bytes() == b"previous"


def test_backup_gives_up_after_repeated_collisions(
    entry: _PublicationEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(*_args: object, **_kwargs: object) -> None:
        raise FileExistsError

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(PublicationError, match="cannot allocate output backup") as caught:
        _prepare(entry)
    assert caught.value.code == RejectionCode.OUTPUT_IO


def test_backup_reports_link_failure(
    entry: _PublicationEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(*_args: object, **_kwargs: object) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(PublicationError, match="cannot back up existing output"):
        _prepare(entry)


def test_restore_reports_replace_failure(
    entry: _PublicationEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry.path.write_bytes(b"previous")
    _prepare(entry)
    assert entry.backup is not None
    backup = entry.path.with_name(entry.backup)
    candidate = entry.path.with_name("candidate.pdf")
    candidate.write_bytes(b"verified output")
    candidate.replace(entry.path)
    entry.published = _published_identity(entry.path.stat())

    def replace(*_args: object, **_kwargs: object) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "replace", replace)
    failure = entry.rollback()
    assert failure is not None
    assert str(backup) in failure
    assert backup.read_bytes() == b"previous"


def test_windows_backup_restores_dangling_symlink(
    entry: _PublicationEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish, "_WINDOWS", True)
    entry.path.symlink_to("missing.pdf")
    _prepare(entry)
    assert entry.backup is not None
    assert entry.path.with_name(entry.backup).readlink() == Path("missing.pdf")

    candidate = entry.path.with_name("candidate.pdf")
    candidate.write_bytes(b"verified output")
    candidate.replace(entry.path)
    entry.published = _published_identity(entry.path.stat())

    assert entry.rollback() is None
    assert entry.path.readlink() == Path("missing.pdf")
    assert not list(entry.path.parent.glob(".nvert-*"))
