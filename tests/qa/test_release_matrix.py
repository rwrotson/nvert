import hashlib
import json
from pathlib import Path

import pikepdf
import pytest

from nvert_qa.release_matrix import _FIXTURES, _SCENARIOS, _document, _export_package, _preservation


def test_mixed_release_fixture_preserves_structure_and_inverts_image(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="mixed")
    _document(expected, b"0.8 g", b"0 g", fixture="mixed", invert_image=True)

    assert _preservation(source, expected, "mixed")["status"] == "PASS"
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        before = original.pages[0].obj.Resources.XObject.Im1.read_bytes()
        after = inverted.pages[0].obj.Resources.XObject.Im1.read_bytes()
    assert after == bytes(255 - component for component in before)

    changed = tmp_path / "changed.pdf"
    with pikepdf.open(expected) as altered:
        altered.pages[0].obj.Annots[0].A.URI = "https://changed.test/"
        altered.save(changed)
    with pytest.raises(RuntimeError, match="structure preservation"):
        _preservation(source, changed, "mixed")


def test_manual_viewer_package_has_complete_checksums_and_does_not_overwrite(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for fixture in _FIXTURES:
        _document(source / f"{fixture}-source.pdf", b"0.2 g", b"1 g", fixture=fixture)
        for scenario in _SCENARIOS:
            stem = f"{fixture}-{scenario.name}"
            _document(source / f"{stem}.pdf", b"0.8 g", b"0 g", fixture=fixture)
            _document(source / f"{stem}-expected.pdf", b"0.8 g", b"0 g", fixture=fixture)
            (source / f"{stem}.json").write_text("{}\n")
    destination = tmp_path / "package"

    _export_package(source, destination, b'{"schema_version":2}\n')

    manifest = json.loads((destination / "manifest.json").read_text())
    assert len(manifest["files"]) == 27
    assert all(
        hashlib.sha256((destination / name).read_bytes()).hexdigest() == digest
        for name, digest in manifest["files"].items()
    )
    assert len((destination / "SHA256SUMS").read_text().splitlines()) == 27
    assert "[mixed-invert.pdf](mixed-invert.pdf)" in (destination / "README.md").read_text()
    with pytest.raises(FileExistsError, match="already exists"):
        _export_package(source, destination, b"changed")
