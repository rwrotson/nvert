from pathlib import Path

import pikepdf
import pytest

from nvert_qa.release_matrix import _document, _preservation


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
