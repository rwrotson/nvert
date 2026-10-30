import ast
from io import BytesIO
from pathlib import Path

import pikepdf
from pypdf import PdfReader
from pypdf.generic import DictionaryObject, IndirectObject, NameObject

from nvert.services.pdf_v2.entries import resolved_get, unresolved_get

_PDF_V2 = Path(__file__).resolve().parents[3] / "src" / "nvert" / "services" / "pdf_v2"
# These modules read pikepdf objects, whose get resolves references; inline image dictionaries
# cannot hold references.
_EXEMPT = frozenset({"writer.py", "verify.py", "errors.py", "inline_syntax.py"})


def _indirect_dictionary() -> tuple[DictionaryObject, PdfReader]:
    pdf = pikepdf.new()
    pdf.Root.Probe = pikepdf.Dictionary(Value=pdf.make_indirect(pikepdf.Dictionary(Kind=1)))
    output = BytesIO()
    pdf.save(output)
    reader = PdfReader(BytesIO(output.getvalue()))
    root = reader.trailer["/Root"]
    assert isinstance(root, DictionaryObject)
    probe = root["/Probe"]
    assert isinstance(probe, DictionaryObject)
    return probe, reader


def test_resolved_get_follows_an_indirect_value() -> None:
    probe, _ = _indirect_dictionary()

    assert isinstance(probe.get("/Value"), IndirectObject)
    value = resolved_get(probe, "/Value")
    assert isinstance(value, DictionaryObject)
    kind = value["/Kind"]
    assert isinstance(kind, int)
    assert kind == 1
    assert resolved_get(probe, "/Missing") is None
    assert resolved_get(probe, "/Missing", 7) == 7


def test_unresolved_get_keeps_the_reference() -> None:
    probe, _ = _indirect_dictionary()

    assert isinstance(unresolved_get(probe, "/Value"), IndirectObject)
    assert unresolved_get(probe, "/Missing") is None
    assert unresolved_get({"/Name": "plain"}, "/Name") is None
    assert str(unresolved_get({"/Name": NameObject("/A")}, "/Name")) == "/A"


def test_pdf_v2_never_calls_get_with_a_pdf_name() -> None:
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in sorted(_PDF_V2.glob("*.py"))
        if path.name not in _EXEMPT
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and node.args[0].value.startswith("/")
    ]

    assert offenders == [], "use resolved_get or unresolved_get from pdf_v2.entries"
