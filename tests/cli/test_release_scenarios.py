import hashlib
import json
from pathlib import Path
from typing import cast

import pikepdf
import pytest
from pypdf import PdfReader
from pypdf.generic import ArrayObject
from typer.testing import CliRunner

from nvert.cli.app import app


@pytest.fixture
def document(tmp_path: Path) -> Path:
    """Create a colored page with extractable text, metadata, and a URI annotation."""
    source = tmp_path / "scenario.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Contents = pdf.make_stream(
            b"0.2 g 0 0 612 792 re f 1 g BT /F1 12 Tf 10 10 Td (keep) Tj ET"
        )
        page.obj.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(
                F1=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
        )
        page.obj.Annots = pikepdf.Array(
            [
                pdf.make_indirect(
                    pikepdf.Dictionary(
                        Type=pikepdf.Name.Annot,
                        Subtype=pikepdf.Name.Link,
                        Rect=pikepdf.Array([0, 0, 20, 20]),
                        A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/"),
                    )
                )
            ]
        )
        pdf.docinfo["/Title"] = "Preserved scenario"
        pdf.save(source)
    return source


@pytest.mark.parametrize(
    ("command", "options", "suffix"),
    [
        ("invert", ["--canvas", "preserve"], "inverted"),
        ("background", ["--color", "#202020"], "background"),
        ("replace", ["--from", "#333333", "--to", "#404040"], "replaced"),
        ("set", ["--target", "paths", "--color", "#202020"], "set"),
    ],
)
def test_color_commands_preserve_text_links_and_metadata(
    document: Path, tmp_path: Path, command: str, options: list[str], suffix: str
) -> None:
    report = tmp_path / "result.json"
    result = CliRunner().invoke(
        app, ["-f", "json", command, str(document), *options, "--report", str(report)]
    )

    assert result.exit_code == 0, result.output
    output = document.with_name(f"scenario_{suffix}.pdf")
    source_bytes = document.read_bytes()
    output_bytes = output.read_bytes()
    assert output_bytes.startswith(source_bytes)
    payload = json.loads(report.read_text())
    assert payload["status"] == "complete"
    assert payload["preservation"]["verified"] is True
    assert payload["input_sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert payload["output_sha256"] == hashlib.sha256(output_bytes).hexdigest()

    original = PdfReader(document)
    transformed = PdfReader(output)
    assert len(transformed.pages) == len(original.pages) == 1
    assert transformed.pages[0].mediabox == original.pages[0].mediabox
    assert transformed.pages[0].extract_text() == original.pages[0].extract_text() == "keep"
    assert transformed.metadata is not None
    assert original.metadata is not None
    assert transformed.metadata.title == original.metadata.title == "Preserved scenario"
    original_link = cast(ArrayObject, original.pages[0]["/Annots"])[0].get_object()
    transformed_link = cast(ArrayObject, transformed.pages[0]["/Annots"])[0].get_object()
    assert transformed_link["/A"]["/URI"] == original_link["/A"]["/URI"]
