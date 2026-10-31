import copy
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pikepdf
import pytest
from nvert_native import (
    InterpretPolicy,
    ScanPolicy,
    _interpret_worker,
    interpret_document_pages,
    isolated,
)
from nvert_native.isolated import (
    IsolatedPage,
    NativeWorkerError,
    WorkerPolicy,
    open_isolated_document,
)

_CONTENT = (
    b"/CS0 cs 1 0 0 sc 0 0 10 10 re f",
    b" BT /F1 12 Tf 2 Tr (x) Tj ET /Mask Do 0.5 G",
)


def _make_pdf(path: Path, pages: int = 1, contents: tuple[bytes, ...] = _CONTENT) -> bytes:
    pdf = pikepdf.new()
    mask = pdf.make_stream(
        b"\x00",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        ImageMask=True,
    )
    resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(CS0=pikepdf.Array([pikepdf.Name.DeviceRGB])),
        Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Subtype=pikepdf.Name.Type1)),
        XObject=pikepdf.Dictionary(Mask=mask),
    )
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(10, 10))
        page.obj.Resources = resources
        page.obj.Contents = pikepdf.Array([pdf.make_stream(item) for item in contents])
    pdf.save(path)
    return path.read_bytes()


def _interpret_isolated(
    source: bytes, pages: list[int], policy: WorkerPolicy | None = None
) -> tuple[IsolatedPage, ...]:
    with open_isolated_document(source, policy) as document:
        return document.interpret_pages(pages)


def test_isolated_interpretation_matches_direct_native_result(tmp_path: Path) -> None:
    path = tmp_path / "input.pdf"
    source = _make_pdf(path)

    (direct,) = interpret_document_pages(str(path), [0])
    (page,) = _interpret_isolated(source, [0])

    assert [(span.offset, span.kind, span.raw) for span in page.spans] == [
        (span.offset, span.kind, span.raw) for span in direct.spans
    ]
    assert [(op.op, op.family, op.resource, op.space_source) for op in page.color_ops] == [
        ("cs", "DeviceRGB", b"/CS0", 0),
        ("sc", "DeviceRGB", b"", 0),
        ("G", "DeviceGray", b"", 2),
    ]
    assert [(paint.kind, paint.fill_source, paint.render_mode) for paint in page.paints] == [
        ("path_fill", 1, -1),
        ("text", 1, 2),
        ("stencil_mask", 1, -1),
    ]
    assert page.paints[1].uses_stroke
    assert page.blocker_count == 0
    assert page.images_skipped == 0
    assert page.spans[page.paints[1].operator_span].object_number != page.spans[0].object_number


def test_isolated_interpretation_splits_pages_into_worker_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _make_pdf(tmp_path / "input.pdf", pages=3)
    commands: list[list[str]] = []
    original = isolated._run_worker

    def record(command: list[str], policy: WorkerPolicy) -> None:
        commands.append(command)
        original(command, policy)

    monkeypatch.setattr(isolated, "_run_worker", record)

    pages = _interpret_isolated(source, [2, 0, 1], WorkerPolicy(max_pages_per_worker=2))

    assert [page.page_index for page in pages] == [2, 0, 1]
    assert [command[4] for command in commands] == ["2,0", "1"]
    assert _interpret_isolated(source, []) == ()


@pytest.mark.parametrize("code", ["WORKER_RSS_LIMIT", "WORKER_MEMORY_LIMIT", "RESULT_LIMIT"])
def test_isolated_interpretation_splits_chunks_that_exceed_a_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    source = _make_pdf(tmp_path / "input.pdf", pages=3)
    commands: list[str] = []
    original = isolated._run_worker

    def limited(command: list[str], policy: WorkerPolicy) -> None:
        commands.append(command[4])
        if "," in command[4]:
            raise NativeWorkerError(code, "chunk is too large")
        original(command, policy)

    monkeypatch.setattr(isolated, "_run_worker", limited)

    pages = _interpret_isolated(source, [2, 0, 1])

    assert [page.page_index for page in pages] == [2, 0, 1]
    assert commands == ["2,0,1", "2", "0,1", "0", "1"]


@pytest.mark.parametrize(
    ("code", "commands"),
    [("WORKER_RSS_LIMIT", ["0,1", "0"]), ("WORKER_TIMEOUT", ["0,1"])],
)
def test_isolated_interpretation_rejects_a_page_that_exceeds_a_limit_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, commands: list[str]
) -> None:
    source = _make_pdf(tmp_path / "input.pdf", pages=2)
    seen: list[str] = []

    def failing(command: list[str], _policy: WorkerPolicy) -> None:
        seen.append(command[4])
        raise NativeWorkerError(code, "limit")

    monkeypatch.setattr(isolated, "_run_worker", failing)

    with pytest.raises(NativeWorkerError) as error:
        _interpret_isolated(source, [0, 1])

    assert error.value.code == code
    assert seen == commands


def test_isolated_interpretation_reports_blockers(tmp_path: Path) -> None:
    source = _make_pdf(tmp_path / "input.pdf", contents=(b"0 0 0 1 k /Sh sh foo",))

    (page,) = _interpret_isolated(source, [0])

    assert [(blocker.code, page.spans[blocker.span].raw) for blocker in page.blockers] == [
        ("MISSING_RESOURCE", b"sh"),
        ("UNSUPPORTED_OPERATOR", b"foo"),
    ]


def test_isolated_interpretation_continues_after_inline_image(tmp_path: Path) -> None:
    content = b"BI /W 1 /H 1 /CS /G /BPC 8 ID x EI 0.5 g 0 0 1 1 re f"
    source = _make_pdf(tmp_path / "inline.pdf", contents=(content,))

    (page,) = _interpret_isolated(source, [0])

    assert page.blockers == ()
    assert page.images_skipped == 1
    assert [
        (image.object_number, page.spans[image.operator_span].raw) for image in page.images
    ] == [(0, b"BI")]
    assert [span.raw for span in page.spans if span.kind == "inline_image"] == [b"x"]
    assert [op.op for op in page.color_ops] == ["g"]
    assert page.spans[page.paints[0].operator_span].raw == b"f"


def _shading_pdf(path: Path) -> Path:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(20, 20))
    shading = pdf.make_indirect(
        pikepdf.Dictionary(
            ShadingType=2,
            ColorSpace=pikepdf.Name.DeviceRGB,
            Coords=[0, 0, 20, 20],
            Function=pikepdf.Dictionary(
                FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 1, 1], N=1
            ),
        )
    )
    pattern = pdf.make_indirect(pikepdf.Dictionary(PatternType=2, Shading=shading))
    page.obj.Resources = pikepdf.Dictionary(
        Shading=pikepdf.Dictionary(S0=shading),
        Pattern=pikepdf.Dictionary(P0=pattern),
    )
    page.obj.Contents = pdf.make_stream(
        b"q 2 2 6 6 re W n /S0 sh Q /S0 sh /Pattern cs /P0 scn 0 0 20 20 re f"
    )
    pdf.save(path)
    return path


def test_isolated_interpretation_records_direct_and_pattern_shadings(tmp_path: Path) -> None:
    path = _shading_pdf(tmp_path / "shadings.pdf")

    (result,) = _interpret_isolated(path.read_bytes(), [0])

    assert result.blocker_count == 0
    assert [(item.kind, item.resource, item.bbox) for item in result.shadings] == [
        ("direct", b"/S0", (2.0, 2.0, 8.0, 8.0)),
        ("direct", b"/S0", None),
        ("pattern", b"/P0", None),
    ]
    assert result.shadings[0].shading == result.shadings[2].shading
    assert result.shadings[0].pattern is None
    assert result.shadings[2].pattern is not None


def test_isolated_interpretation_normalizes_native_errors(tmp_path: Path) -> None:
    source = _make_pdf(tmp_path / "input.pdf")

    with pytest.raises(NativeWorkerError) as malformed:
        _interpret_isolated(b"%PDF-1.4\nnot a pdf", [0])
    with pytest.raises(NativeWorkerError) as outside:
        _interpret_isolated(source, [5])
    small = WorkerPolicy(interpret=InterpretPolicy(ScanPolicy(max_tokens=3)))
    with pytest.raises(NativeWorkerError) as limited:
        _interpret_isolated(source, [0], small)
    with pytest.raises(ValueError, match="nonnegative"):
        _interpret_isolated(source, [-1])

    assert malformed.value.code == "MALFORMED_INPUT"
    assert outside.value.code == "INVALID_REQUEST"
    assert limited.value.code == "RESOURCE_LIMIT"


def test_interpret_worker_passes_through_coded_native_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_path: str, _pages: list[int], _policy: InterpretPolicy) -> None:
        raise RuntimeError("UNSUPPORTED_FILTER: content stream decode failed")

    monkeypatch.setattr(_interpret_worker, "interpret_document_pages", fail)

    with pytest.raises(RuntimeError, match=r"^UNSUPPORTED_FILTER"):
        _interpret_worker._interpret_response("input.pdf", [0], InterpretPolicy(), "digest")


def test_interpret_worker_main_writes_bounded_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "input.pdf"
    _make_pdf(source, pages=2)
    result = tmp_path / "result.json"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    limits = ["4096", "1000", "4", "8", "32", "4", "16", "30", "0", str(64 * 1024 * 1024)]
    monkeypatch.setattr(sys, "argv", ["worker", str(source), "1,0", *limits, digest, str(result)])
    monkeypatch.setattr("nvert_native._worker._apply_cpu_limit", lambda _seconds: None)

    _interpret_worker.main()

    response = json.loads(result.read_text())
    assert response["status"] == "interpreted"
    assert [page["page_index"] for page in response["pages"]] == [1, 0]


@pytest.mark.parametrize(
    ("max_pages_per_worker", "message"),
    [(0, "chunk"), (1.5, "chunk")],
)
def test_worker_policy_validates_page_chunks(max_pages_per_worker: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        WorkerPolicy(max_pages_per_worker=max_pages_per_worker)  # type: ignore[arg-type]


def test_interpret_policy_rejects_nonpositive_limits() -> None:
    with pytest.raises(ValueError, match="positive"):
        InterpretPolicy(max_stack_depth=0)
    with pytest.raises(ValueError, match="positive"):
        InterpretPolicy(max_operands=0)
    with pytest.raises(ValueError, match="positive"):
        InterpretPolicy(max_form_depth=0)
    with pytest.raises(ValueError, match="positive"):
        InterpretPolicy(max_invocations=0)


@pytest.fixture(scope="module")
def valid_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = tmp_path_factory.mktemp("protocol") / "input.pdf"
    _make_pdf(path, contents=(b"/CS0 cs 1 0 0 sc 0 0 10 10 re f BT (x) Tj ET foo",))
    (page,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }


def _page(response: dict[str, object]) -> dict[str, object]:
    pages = response["pages"]
    assert isinstance(pages, list)
    page = pages[0]
    assert isinstance(page, dict)
    return page


def _records(response: dict[str, object], name: str) -> list[dict[str, object]]:
    records = _page(response)[name]
    assert isinstance(records, list)
    return records


def _read(tmp_path: Path, response: dict[str, object]) -> tuple[IsolatedPage, ...]:
    result = tmp_path / "result.json"
    result.write_text(json.dumps(response))
    return isolated._read_interpretation(result, WorkerPolicy(), "0" * 64, (0,))


Mutation = Callable[[dict[str, object]], None]


def _set(name: str, field: str, value: object = None, index: int = 0) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        _records(response, name)[index][field] = value

    return mutate


def _set_page(field: str, value: object) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        _page(response)[field] = value

    return mutate


def _set_response(field: str, value: object) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        response[field] = value

    return mutate


def _drop(name: str, field: str) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        del _records(response, name)[0][field]

    return mutate


def test_valid_protocol_response_is_accepted(
    tmp_path: Path, valid_response: dict[str, object]
) -> None:
    (page,) = _read(tmp_path, copy.deepcopy(valid_response))

    assert page.color_ops[0].resource == b"/CS0"
    assert page.blockers[0].code == "UNSUPPORTED_OPERATOR"


@pytest.mark.parametrize(
    "mutate",
    [
        _set_response("status", "ok"),
        _set_response("pages", []),
        _set_response("pages", [1]),
        _set_page("extra", 1),
        _set_page("page_index", 1),
        _set_page("spans", "x"),
        _set_page("blocker_count", 0),
        _set_page("blocker_count", 2),
        _set_page("images_skipped", -1),
        _set("spans", "offset", 3),
        _set("color_ops", "target", "stroke"),
        _set("color_ops", "target", "both"),
        _set("color_ops", "op", "xx"),
        _set("color_ops", "family", ""),
        _set("color_ops", "family", 1),
        _set("color_ops", "resource", "*"),
        _set("color_ops", "resource", 1),
        _set("color_ops", "resource", "QUFB" * 100),
        _set("color_ops", "operand_spans", [1]),
        _set("color_ops", "operand_spans", [0, 0]),
        _set("color_ops", "operand_spans", ["0"]),
        _set("color_ops", "operand_spans", [99]),
        _set("color_ops", "operator_span", 0),
        _set("color_ops", "operator_span", 10_000),
        _set("color_ops", "first_span", 1),
        _set("color_ops", "instruction", 0, index=1),
        _set("color_ops", "space_source", 1),
        _set("color_ops", "space_source", value=True),
        _drop("color_ops", "space_source"),
        _set("paints", "kind", "image"),
        _set("paints", "intent", "Vivid"),
        _set("paints", "render_mode", 0),
        _set("paints", "render_mode", -1, index=1),
        _set("paints", "uses_stroke", value=True),
        _set("paints", "uses_fill", 1),
        _set("paints", "fill_source", 5),
        _set("paints", "stroke_source", 0),
        _set("paints", "start_span", 10_000),
        _set("paints", "operator_span", 0),
        _set("text_coverage", "axis", "diagonal"),
        _set("text_coverage", "extent", [-1]),
        _set("text_coverage", "operator_span", 0),
        _set("blockers", "code", "OTHER"),
        _set("blockers", "span", -2),
        _set("blockers", "message", ""),
        _set("blockers", "message", "x" * 1_000),
    ],
)
def test_protocol_rejects_inconsistent_records(
    tmp_path: Path, valid_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(valid_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


def test_protocol_rejects_wrong_record_container(
    tmp_path: Path, valid_response: dict[str, object]
) -> None:
    response = copy.deepcopy(valid_response)
    _page(response)["paints"] = [1]

    with pytest.raises(NativeWorkerError, match="paints"):
        _read(tmp_path, response)


def test_protocol_accepts_truncated_blocker_records(tmp_path: Path) -> None:
    path = tmp_path / "input.pdf"
    _make_pdf(path, contents=(b"foo " * 70,))
    (page,) = interpret_document_pages(str(path), [0])
    response: dict[str, object] = {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }

    (isolated_page,) = _read(tmp_path, response)

    assert isolated_page.blocker_count == 70
    assert len(isolated_page.blockers) == 64
    _page(response)["blocker_count"] = 8 * (len(page.spans) + 1) + 1
    with pytest.raises(NativeWorkerError, match="blocker_count"):
        _read(tmp_path, response)


def _make_invocation_pdf(path: Path) -> bytes:
    """Write a page that invokes a Form, a colored Type 3 glyph, and a soft mask."""
    pdf = pikepdf.new()
    form = pdf.make_stream(b"0 0 1 1 re f", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    glyph = pdf.make_stream(b"1 0 d0 0 0 1 rg 0 0 1 1 re f 0 0 1 1 re B")
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type3,
        CharProcs=pikepdf.Dictionary(a=glyph),
        Encoding=pikepdf.Dictionary(Differences=pikepdf.Array([97, pikepdf.Name.a])),
    )
    mask = pdf.make_stream(b"0 0 1 1 re f", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Fm=form),
        Font=pikepdf.Dictionary(T=font),
        ExtGState=pikepdf.Dictionary(
            M=pikepdf.Dictionary(SMask=pikepdf.Dictionary(S=pikepdf.Name.Alpha, G=mask))
        ),
    )
    page.obj.Contents = pdf.make_stream(b"1 0 0 rg /M gs /Fm Do 0 0 1 RG BT /T 1 Tf (a) Tj ET")
    pdf.save(path)
    return path.read_bytes()


@pytest.fixture(scope="module")
def invocation_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = tmp_path_factory.mktemp("invocations") / "input.pdf"
    _make_invocation_pdf(path)
    (page,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }


def test_isolated_interpretation_reports_invocations(tmp_path: Path) -> None:
    source = _make_invocation_pdf(tmp_path / "input.pdf")

    (page,) = _interpret_isolated(source, [0])

    assert [(item.kind, item.parent, item.resource, item.depth) for item in page.invocations] == [
        ("page", -1, b"", 0),
        ("soft_mask", 0, b"", 1),
        ("form", 0, b"/Fm", 1),
        ("type3_glyph", 0, b"/a", 1),
    ]
    mask, form, glyph = page.invocations[1:]
    assert mask.protected
    assert not form.protected
    assert page.spans[mask.caller_span].raw == b"gs"
    assert page.spans[form.caller_span].raw == b"Do"
    assert page.spans[glyph.caller_span].raw == b"Tj"
    assert all(form.owns(paint.operator_span) for paint in page.paints[:1])
    assert [
        (paint.kind, paint.invocation, paint.fill_source, paint.stroke_source)
        for paint in page.paints
    ] == [
        ("path_fill", 2, 0, -1),
        ("path_fill", 3, 2, -2),
        ("path_fill_stroke", 3, 2, -2),
        ("type3_text", 0, 0, 1),
    ]
    assert page.paints[3].uses_stroke
    assert not page.paints[3].uses_fill


def _set_invocation(field: str, value: object, index: int = 2) -> Mutation:
    return _set("invocations", field, value, index)


def _move_paint(index: int, invocation: int) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        _records(response, "paints")[index]["invocation"] = invocation

    return mutate


@pytest.mark.parametrize(
    "mutate",
    [
        _set_page("invocations", []),
        _set_page("invocations", "x"),
        _set_invocation("kind", "form", index=0),
        _set_invocation("parent", 0, index=0),
        _set_invocation("resource", "QUFB", index=0),
        _set_invocation("resource", "*"),
        _set_invocation("resource", 1),
        _set_invocation("first_span", 1, index=0),
        _set_invocation("kind", "page"),
        _set_invocation("parent", 2),
        _set_invocation("parent", 3, index=3),
        _set_invocation("kind", "form", index=1),
        _set_invocation("object_number", 0),
        _set_invocation("generation", -1),
        _set_invocation("caller_span", 0),
        _set_invocation("caller_span", 10_000),
        _set_invocation("first_span", 0),
        _set_invocation("span_count", 1),
        _set_invocation("span_count", 10_000),
        _set_invocation("depth", 2),
        _set_invocation("kind", "type3_glyph"),
        _set_invocation("object_number", 999),
        _set("color_ops", "invocation", 2),
        _set("color_ops", "invocation", 9),
        _set("color_ops", "space_source", -1, index=2),
        _set("paints", "invocation", 3),
        _set("paints", "invocation", 0),
        _set("paints", "invocation", 1),
        _set("paints", "fill_source", -2),
        _set("paints", "fill_source", -1, index=1),
        _set("paints", "fill_source", 3),
        _set("paints", "fill_source", -2, index=1),
        _set("paints", "fill_source", 0, index=1),
        _set("paints", "render_mode", 1, index=3),
        _set("paints", "uses_stroke", value=False, index=3),
        _set("paints", "kind", "text", index=1),
        _move_paint(3, 3),
    ],
)
def test_protocol_rejects_inconsistent_invocations(
    tmp_path: Path, invocation_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(invocation_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


def test_protocol_accepts_invocation_records(
    tmp_path: Path, invocation_response: dict[str, object]
) -> None:
    (page,) = _read(tmp_path, copy.deepcopy(invocation_response))

    assert page.invocations[3].end_span == len(page.spans)
    assert page.color_ops[2].invocation == 3
    assert page.invocations[1].protected


def test_protocol_rejects_nested_invocations_of_glyphs(
    tmp_path: Path, invocation_response: dict[str, object]
) -> None:
    response = copy.deepcopy(invocation_response)
    invocations = _records(response, "invocations")
    glyph = dict(invocations[3])
    first, count = glyph["first_span"], glyph["span_count"]
    assert isinstance(first, int)
    assert isinstance(count, int)
    invocations.append(
        {**glyph, "parent": 3, "depth": 2, "first_span": first + count, "span_count": 0}
    )

    with pytest.raises(NativeWorkerError, match="glyph invokes"):
        _read(tmp_path, response)


def _make_appearance_pdf(path: Path) -> None:
    """Write a page whose annotation appearances paint and invoke a Form."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Contents = pdf.make_stream(b"0.5 g 1 1 2 2 re f")
    inner = pdf.make_stream(b"0 0 1 1 re S", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    inner.BBox = pikepdf.Array([0, 0, 1, 1])
    first = pdf.make_stream(
        b"0 0 10 10 re f /Fm Do",
        BBox=pikepdf.Array([0, 0, 10, 10]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=inner)),
    )
    second = pdf.make_stream(b"1 g 0 0 1 1 re f", BBox=pikepdf.Array([0, 0, 1, 1]))
    page.obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Subtype=pikepdf.Name.Square,
                    Rect=pikepdf.Array([0, 0, 10, 10]),
                    AP=pikepdf.Dictionary(N=stream),
                )
            )
            for stream in (first, second)
        ]
    )
    pdf.save(path)


@pytest.fixture(scope="module")
def appearance_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = tmp_path_factory.mktemp("appearances") / "input.pdf"
    _make_appearance_pdf(path)
    (page,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }


def test_protocol_accepts_annotation_appearances(
    tmp_path: Path, appearance_response: dict[str, object]
) -> None:
    (page,) = _read(tmp_path, copy.deepcopy(appearance_response))

    assert [
        (item.kind, item.parent, item.resource, item.annotation) for item in page.invocations
    ] == [
        ("page", -1, b"", False),
        ("appearance", 0, b"/N", True),
        ("form", 1, b"/Fm", True),
        ("appearance", 0, b"/N", True),
    ]
    assert [(paint.invocation, paint.fill_source) for paint in page.paints] == [
        (0, 0),
        (1, -1),
        (2, -1),
        (3, 1),
    ]
    assert page.background.kind == "path_fill"


def _without_page_paint(response: dict[str, object]) -> None:
    """Drop the page's own paint so that only appearances paint."""
    paints = _records(response, "paints")
    del paints[0]
    _page(response)["background"] = {
        **_page(response)["background"],  # type: ignore[dict-item]
        "kind": "path_fill",
        "paint": 0,
    }


@pytest.mark.parametrize(
    "mutate",
    [
        _set("invocations", "parent", 2, index=3),
        _set("invocations", "caller_span", 0, index=1),
        _set("invocations", "depth", 2, index=1),
        _set("invocations", "resource", "L1N=", index=1),
        _set("invocations", "parent", 0, index=2),
        _set("paints", "fill_source", 0, index=3),
        _without_page_paint,
    ],
)
def test_protocol_rejects_inconsistent_appearances(
    tmp_path: Path, appearance_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(appearance_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


@pytest.fixture(scope="module")
def blend_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = tmp_path_factory.mktemp("blend") / "input.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(10, 10))
    state = pdf.make_indirect(pikepdf.Dictionary(BM=pikepdf.Array([pikepdf.Name.Multiply])))
    page.obj.Resources = pikepdf.Dictionary(
        ExtGState=pikepdf.Dictionary(M=state, D=pikepdf.Dictionary(BM=pikepdf.Name.Screen))
    )
    page.obj.Contents = pdf.make_stream(b"/M gs /D gs 0 0 1 1 re f")
    pdf.save(path)
    (interpreted,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(interpreted)],
    }


def test_blend_records_are_accepted(tmp_path: Path, blend_response: dict[str, object]) -> None:
    (page,) = _read(tmp_path, copy.deepcopy(blend_response))

    assert [(item.resource, item.modes) for item in page.blends] == [
        (b"/M", ("/Multiply",)),
        (b"/D", ("/Screen",)),
    ]
    assert page.blends[0].state is not None
    assert page.blends[1].state is None


@pytest.mark.parametrize(
    "mutate",
    [
        _set("blends", "operator_span", 0),
        _set("blends", "invocation", 5),
        _set("blends", "state_object", -1),
        _set("blends", "state_generation", 1, index=1),
        _set("blends", "modes", []),
        _set("blends", "modes", ["/Normal"]),
        _set("blends", "modes", ["/Difference"]),
        _set("blends", "modes", "/Multiply"),
        _set("blends", "protected_role", value=True),
        _drop("blends", "resource"),
    ],
)
def test_protocol_rejects_invalid_blend_records(
    tmp_path: Path, blend_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(blend_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


@pytest.fixture(scope="module")
def shading_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = _shading_pdf(tmp_path_factory.mktemp("shading") / "input.pdf")
    (interpreted,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(interpreted)],
    }


@pytest.mark.parametrize(
    "mutate",
    [
        _set("shadings", "has_bbox", value=True, index=2),
        _set("shadings", "bbox", [1.0, 1.0, 2.0, 2.0], index=1),
        _set("shadings", "bbox", [8.0, 8.0, 2.0, 2.0]),
        _drop("shadings", "has_bbox"),
    ],
)
def test_protocol_rejects_invalid_shading_bounds(
    tmp_path: Path, shading_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(shading_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"
