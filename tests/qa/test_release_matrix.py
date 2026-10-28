import hashlib
import json
from pathlib import Path

import pikepdf
import pytest

from nvert_qa.release_matrix import (
    _FIXTURES,
    _alpha_value,
    _annotation_color,
    _document,
    _export_package,
    _fixture_scenarios,
    _icc_indexed_spaces,
    _mesh_vertices,
    _preservation,
    _shading_geometry,
    _shared_form,
    _soft_mask_samples,
    _type3_font,
    _uncolored_cell,
)


def test_mixed_release_fixture_preserves_structure_and_inverts_image(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="mixed")
    _document(expected, b"0.8 g", b"0 g", fixture="mixed", inverted=True)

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


def test_annotation_release_fixture_preserves_square_geometry(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="annotation")
    _document(expected, b"0.8 g", b"0 g", fixture="annotation")

    assert _preservation(source, expected, "annotation")["status"] == "PASS"
    assert _annotation_color(source) == (0.2,)
    assert _annotation_color(expected) == (0.8,)
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        assert original.pages[0].obj.Annots[0].AP.N.read_bytes() == b"0.2 g 0 0 100 100 re f"
        assert inverted.pages[0].obj.Annots[0].AP.N.read_bytes() == b"0.8 g 0 0 100 100 re f"
    changed = tmp_path / "changed.pdf"
    with pikepdf.open(expected) as altered:
        altered.pages[0].obj.Annots[0].Rect = pikepdf.Array([0, 0, 10, 10])
        altered.save(changed)
    with pytest.raises(RuntimeError, match="structure preservation"):
        _preservation(source, changed, "annotation")


def test_rotated_release_fixture_preserves_page_boxes(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="rotated")
    _document(expected, b"0.8 g", b"0 g", fixture="rotated")

    structure = _preservation(source, expected, "rotated")
    assert structure["media_box"] == ("30", "40", "642", "832")
    assert structure["crop_box"] == ("60", "80", "582", "752")
    assert structure["rotation"] == 90

    changed = tmp_path / "changed.pdf"
    with pikepdf.open(expected) as altered:
        altered.pages[0].obj.Rotate = 180
        altered.save(changed)
    with pytest.raises(RuntimeError, match="structure preservation"):
        _preservation(source, changed, "rotated")


def test_alpha_release_fixture_preserves_constant_coverage(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="alpha")
    _document(expected, b"0.8 g", b"0 g", fixture="alpha")

    assert _preservation(source, expected, "alpha")["status"] == "PASS"
    assert _alpha_value(source) == _alpha_value(expected) == 0.5

    changed = tmp_path / "changed.pdf"
    with pikepdf.open(expected) as altered:
        altered.pages[0].obj.Resources.ExtGState.GS0.ca = 0.75
        altered.save(changed)
    with pytest.raises(RuntimeError, match="graphics-state preservation"):
        _preservation(source, changed, "alpha")


def test_shared_form_release_fixture_checks_both_pages_and_resource_identity(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="shared_form")
    _document(expected, b"0.8 g", b"0 g", fixture="shared_form")

    assert _shared_form(source)
    assert _shared_form(expected)
    structure = _preservation(source, expected, "shared_form")
    assert structure["pages"] == 2
    page_structures = structure["page_structures"]
    assert isinstance(page_structures, tuple)
    assert len(page_structures) == 2

    changed = tmp_path / "changed.pdf"
    with pikepdf.open(expected) as altered:
        altered.pages[1].obj.MediaBox = pikepdf.Array([0, 0, 300, 300])
        altered.save(changed)
    with pytest.raises(RuntimeError, match="structure preservation"):
        _preservation(source, changed, "shared_form")

    unshared = tmp_path / "unshared.pdf"
    with pikepdf.open(expected) as altered:
        original = altered.pages[1].obj.Resources.XObject.Fm1
        separate = altered.make_stream(original.read_bytes())
        separate.Type = pikepdf.Name.XObject
        separate.Subtype = pikepdf.Name.Form
        separate.BBox = pikepdf.Array([0, 0, 80, 80])
        separate.Resources = pikepdf.Dictionary()
        altered.pages[1].obj.Resources.XObject.Fm1 = separate
        altered.save(unshared)
    with pytest.raises(RuntimeError, match="resource-sharing preservation"):
        _preservation(source, unshared, "shared_form")


@pytest.mark.parametrize("fixture", ["tiling_pattern", "axial_shading", "radial_shading"])
def test_complex_color_release_fixtures_have_independent_expected_colors(
    tmp_path: Path, fixture: str
) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture=fixture)
    _document(expected, b"0.8 g", b"0 g", fixture=fixture, inverted=True)

    assert _preservation(source, expected, fixture)["status"] == "PASS"
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        if fixture == "tiling_pattern":
            before = original.pages[0].obj.Resources.Pattern.P0.read_bytes()
            after = inverted.pages[0].obj.Resources.Pattern.P0.read_bytes()
            assert before == b"0.4 g 0 0 5 5 re f\n"
            assert after == b"0.6 g 0 0 5 5 re f\n"
        else:
            before_function = original.pages[0].obj.Resources.Shading.S0.Function
            after_function = inverted.pages[0].obj.Resources.Shading.S0.Function
            assert tuple(float(value) for value in before_function.C0) == (0.2,)
            assert tuple(float(value) for value in after_function.C0) == (0.8,)
            assert tuple(float(value) for value in before_function.C1) == (0.8,)
            assert tuple(float(value) for value in after_function.C1) == (0.2,)


def test_lattice_mesh_release_fixture_preserves_vertices_and_inverts_colors(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="lattice_mesh")
    _document(expected, b"0.8 g", b"0 g", fixture="lattice_mesh", inverted=True)

    before = _mesh_vertices(source)
    after = _mesh_vertices(expected)
    assert _preservation(source, expected, "lattice_mesh")["status"] == "PASS"
    assert before == after
    assert len(before) == 20
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        before_decode = tuple(
            float(value) for value in original.pages[0].Resources.Shading.S0.Decode
        )
        after_decode = tuple(
            float(value) for value in inverted.pages[0].Resources.Shading.S0.Decode
        )
    assert before_decode == (0, 255, 0, 255, 0, 1, 0, 1, 0, 1)
    assert after_decode == (0, 255, 0, 255, 1, 0, 1, 0, 1, 0)


def test_soft_mask_release_fixture_preserves_coverage_and_inverts_samples(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="soft_mask_image")
    _document(expected, b"0.8 g", b"0 g", fixture="soft_mask_image", inverted=True)

    assert _preservation(source, expected, "soft_mask_image")["status"] == "PASS"
    assert _soft_mask_samples(source) == _soft_mask_samples(expected) == bytes((255, 128, 64, 0))
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        before = original.pages[0].obj.Resources.XObject.Im1.read_bytes()
        after = inverted.pages[0].obj.Resources.XObject.Im1.read_bytes()
    assert after == bytes(255 - sample for sample in before)


def test_manual_viewer_package_has_complete_checksums_and_does_not_overwrite(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for fixture in _FIXTURES:
        _document(source / f"{fixture}-source.pdf", b"0.2 g", b"1 g", fixture=fixture)
        for scenario in _fixture_scenarios(fixture):
            stem = f"{fixture}-{scenario.name}"
            _document(source / f"{stem}.pdf", b"0.8 g", b"0 g", fixture=fixture)
            _document(source / f"{stem}-expected.pdf", b"0.8 g", b"0 g", fixture=fixture)
            (source / f"{stem}.json").write_text("{}\n")
    destination = tmp_path / "package"

    _export_package(source, destination, b'{"schema_version":2}\n')

    manifest = json.loads((destination / "manifest.json").read_text())
    assert len(manifest["files"]) == 105
    assert all(
        hashlib.sha256((destination / name).read_bytes()).hexdigest() == digest
        for name, digest in manifest["files"].items()
    )
    assert len((destination / "SHA256SUMS").read_text().splitlines()) == 105
    assert "[mixed-invert.pdf](mixed-invert.pdf)" in (destination / "README.md").read_text()
    assert "annotation-background" not in (destination / "README.md").read_text()
    with pytest.raises(FileExistsError, match="already exists"):
        _export_package(source, destination, b"changed")


def test_radial_shading_release_fixture_preserves_circles(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    moved = tmp_path / "moved.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="radial_shading")
    _document(expected, b"0.8 g", b"0 g", fixture="radial_shading", inverted=True)

    assert _shading_geometry(source) == (
        3,
        (172.0, 122.0, 0.0, 172.0, 122.0, 80.0),
        (True, True),
        (0.0, 1.0),
    )
    assert _shading_geometry(expected) == _shading_geometry(source)
    with pikepdf.open(expected) as altered:
        altered.pages[0].obj.Resources.Shading.S0.Coords = pikepdf.Array(
            [172, 122, 0, 172, 122, 60]
        )
        altered.save(moved)
    with pytest.raises(RuntimeError, match="shading geometry preservation"):
        _preservation(source, moved, "radial_shading")


def test_uncolored_pattern_release_fixture_inverts_only_scn_operands(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    painted = tmp_path / "painted.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="uncolored_pattern")
    _document(expected, b"0.8 g", b"0 g", fixture="uncolored_pattern", inverted=True)

    assert _preservation(source, expected, "uncolored_pattern")["status"] == "PASS"
    assert _uncolored_cell(source) == _uncolored_cell(expected)
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        assert b"/Cs0 cs 0.2 0.4 0.6 /P0 scn" in original.pages[0].Contents.read_bytes()
        assert b"/Cs0 cs 0.8 0.6 0.4 /P0 scn" in inverted.pages[0].Contents.read_bytes()
        inverted.pages[0].obj.Resources.Pattern.P0.write(b"0.5 g 0 0 5 5 re f\n")
        inverted.save(painted)
    with pytest.raises(RuntimeError, match="cell preservation"):
        _preservation(source, painted, "uncolored_pattern")


def test_icc_indexed_release_fixture_keeps_profile_and_palette(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    repainted = tmp_path / "repainted.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="icc_indexed")
    _document(expected, b"0.8 g", b"0 g", fixture="icc_indexed", inverted=True)

    assert _preservation(source, expected, "icc_indexed")["status"] == "PASS"
    profile, channels, base, high, palette = _icc_indexed_spaces(source)
    assert isinstance(profile, bytes)
    assert profile[36:40] == b"acsp"
    assert int.from_bytes(profile[:4]) == len(profile)
    assert (channels, base, high) == (3, "/DeviceRGB", 3)
    assert isinstance(palette, bytes)
    assert palette[3:6] == bytes(255 - sample for sample in palette[:3])
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        before = original.pages[0].Contents.read_bytes()
        after = inverted.pages[0].Contents.read_bytes()
        assert b"/CsI cs 1 1 1 sc" in before
        assert b"/CsX cs 0 sc" in before
        assert b"/CsI cs 0 0 0 sc" in after
        assert b"/CsX cs 1 sc" in after
        lookup = inverted.pages[0].obj.Resources.ColorSpace.CsX
        lookup[3] = pikepdf.String(bytes(12))
        inverted.save(repainted)
    with pytest.raises(RuntimeError, match="color space preservation"):
        _preservation(source, repainted, "icc_indexed")


def test_type3_release_fixture_changes_only_glyph_and_text_colors(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected = tmp_path / "expected.pdf"
    widened = tmp_path / "widened.pdf"
    _document(source, b"0.2 g", b"1 g", fixture="type3_glyphs")
    _document(expected, b"0.8 g", b"0 g", fixture="type3_glyphs", inverted=True)

    assert _preservation(source, expected, "type3_glyphs")["status"] == "PASS"
    assert _type3_font(source) == _type3_font(expected)
    with pikepdf.open(source) as original, pikepdf.open(expected) as inverted:
        before = original.pages[0].obj.Resources.Font.T3.CharProcs.a.read_bytes()
        after = inverted.pages[0].obj.Resources.Font.T3.CharProcs.a.read_bytes()
        assert b"0.2 g" in before
        assert b"0.8 g" in after
        assert b"0.3 g BT" in original.pages[0].Contents.read_bytes()
        assert b"0.7 g BT" in inverted.pages[0].Contents.read_bytes()
        inverted.pages[0].obj.Resources.Font.T3.Widths = pikepdf.Array([900, 1000])
        inverted.save(widened)
    with pytest.raises(RuntimeError, match="glyph program preservation"):
        _preservation(source, widened, "type3_glyphs")
