import base64
import copy
import hashlib
import json
import struct
import sys
from pathlib import Path

import pikepdf
import pytest
from nvert_native import (
    _color_worker,
    _interpret_worker,
    convert_profile_colors,
    convert_space_colors,
    interpret_document_pages,
    isolated,
)
from nvert_native.isolated import (
    ColorRequest,
    ColorResult,
    NativeWorkerError,
    WorkerPolicy,
    convert_colors_isolated,
    open_isolated_document,
)

_D50 = (0.9642, 1.0, 0.8249)
# sRGB primaries adapted to D50, as in common v2 display profiles.
_COLORANTS = ((0.4361, 0.2225, 0.0139), (0.3851, 0.7169, 0.0971), (0.1431, 0.0606, 0.7141))


def _s15(value: float) -> bytes:
    return struct.pack(">i", round(value * 65536))


def _xyz(values: tuple[float, float, float]) -> bytes:
    return b"XYZ \0\0\0\0" + b"".join(_s15(item) for item in values)


def _curve(gamma: float) -> bytes:
    return b"curv\0\0\0\0" + struct.pack(">IH", 1, round(gamma * 256)) + b"\0\0"


def _icc(channels: int, gamma: float = 2.2) -> bytes:
    """Build a minimal v2 matrix/TRC display profile."""
    tags: list[tuple[bytes, bytes]] = [(b"wtpt", _xyz(_D50))]
    if channels == 1:
        tags.append((b"kTRC", _curve(gamma)))
    else:
        tags += [
            (name, _xyz(value))
            for name, value in zip((b"rXYZ", b"gXYZ", b"bXYZ"), _COLORANTS, strict=True)
        ]
        tags += [(name, _curve(gamma)) for name in (b"rTRC", b"gTRC", b"bTRC")]
    offset = 128 + 4 + 12 * len(tags)
    table, data = bytearray(struct.pack(">I", len(tags))), bytearray()
    for name, body in tags:
        table += name + struct.pack(">II", offset + len(data), len(body))
        data += body + b"\0" * (-len(body) % 4)
    size = 128 + len(table) + len(data)
    space = b"GRAY" if channels == 1 else b"RGB "
    header = (
        struct.pack(">I4sI", size, b"\0" * 4, 0x02100000)
        + b"mntr"
        + space
        + b"XYZ "
        + b"\0" * 12
        + b"acsp"
        + b"\0" * 24
        + struct.pack(">I", 0)
        + b"".join(_s15(item) for item in _D50)
        + b"\0" * 48
    )
    assert len(header) == 128
    return header + table + data


def test_native_conversion_maps_gray_gamma_through_luminance() -> None:
    # The curve stores its gamma as u8Fixed8.
    linear = 0.5 ** (round(2.2 * 256) / 256)
    expected = 1.055 * linear ** (1 / 2.4) - 0.055

    ((screen,),) = convert_profile_colors(_icc(1), 1, to_screen=True, values=[[0.5]])
    ((profile,),) = convert_profile_colors(_icc(1), 1, to_screen=False, values=[[screen]])

    assert screen == pytest.approx(expected, abs=1e-4)
    assert profile == pytest.approx(0.5, abs=1e-5)


def test_isolated_conversion_round_trips_and_reports_rejections() -> None:
    color = (0.25, 0.5, 0.75)
    forward, rejected, oversized = convert_colors_isolated(
        [
            ColorRequest(_icc(3, 1.8), 3, to_screen=True, values=(color,)),
            ColorRequest(_icc(1), 3, to_screen=True, values=(color,)),
            ColorRequest(b"\0" * (4 * 1024 * 1024 + 1), 1, to_screen=True, values=()),
        ]
    )
    (back,) = convert_colors_isolated(
        [ColorRequest(_icc(3, 1.8), 3, to_screen=False, values=forward.values)]
    )

    assert back.values[0] == pytest.approx(color, abs=1e-5)
    assert rejected == ColorResult(
        (), "UNSUPPORTED_COLOR_SPACE: ICC profile color space differs from /N"
    )
    assert oversized.rejection.startswith("RESOURCE_LIMIT:")
    assert convert_colors_isolated([]) == ()


@pytest.mark.parametrize(
    ("channels", "values", "message"),
    [
        (2, (), "channel count"),
        (3, ((0.5,),), "finite"),
        (1, ((float("nan"),),), "finite"),
    ],
)
def test_color_requests_validate_their_values(
    channels: int, values: tuple[tuple[float, ...], ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        ColorRequest(b"", channels, to_screen=True, values=values)


def test_isolated_conversion_bounds_its_payload() -> None:
    with pytest.raises(NativeWorkerError) as error:
        convert_colors_isolated(
            [ColorRequest(b"\0" * 1024, 1, to_screen=True, values=())],
            WorkerPolicy(max_input_bytes=100),
        )

    assert error.value.code == "RESOURCE_LIMIT"


def test_isolated_conversion_rejects_screen_colors_outside_the_unit_range() -> None:
    with pytest.raises(NativeWorkerError) as error:
        convert_colors_isolated([ColorRequest(_icc(1), 1, to_screen=False, values=((1.5,),))])

    assert error.value.code == "INVALID_REQUEST"


_REQUEST = ColorRequest(b"profile", 3, to_screen=True, values=((0.1, 0.2, 0.3),))


@pytest.mark.parametrize(
    "results",
    [
        "x",
        [],
        [1],
        [{"values": [[0.1, 0.2]]}],
        [{"values": []}],
        [{"values": [[0.1, 0.2, float("inf")]]}],
        [{"values": [[0.1, 0.2, 0.3]], "extra": 1}],
        [{"rejection": "OTHER: profile"}],
        [{"rejection": 1}],
    ],
)
def test_isolated_conversion_validates_results(
    monkeypatch: pytest.MonkeyPatch, results: object
) -> None:
    def write(command: list[str], _policy: WorkerPolicy) -> None:
        digest = command[-2]
        Path(command[-1]).write_text(
            json.dumps({"status": "converted", "input_sha256": digest, "results": results})
        )

    monkeypatch.setattr(isolated, "_run_worker", write)

    with pytest.raises(NativeWorkerError) as error:
        convert_colors_isolated([_REQUEST])

    assert error.value.code == "WORKER_PROTOCOL"


def test_isolated_conversion_requires_a_converted_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def write(command: list[str], _policy: WorkerPolicy) -> None:
        Path(command[-1]).write_text(json.dumps({"status": "ok", "input_sha256": command[-2]}))

    monkeypatch.setattr(isolated, "_run_worker", write)

    with pytest.raises(NativeWorkerError, match="no colors"):
        convert_colors_isolated([_REQUEST])


def test_isolated_conversion_reports_payload_write_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_path: Path, _data: bytes) -> int:
        raise OSError

    monkeypatch.setattr(Path, "write_bytes", fail)

    with pytest.raises(NativeWorkerError) as error:
        convert_colors_isolated([_REQUEST])

    assert error.value.code == "INPUT_IO"


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[]", b'{"requests": 1}', b'{"requests": [1]}', b'{"requests": [{}]}'],
)
def test_color_worker_rejects_invalid_payloads(tmp_path: Path, payload: bytes) -> None:
    source = tmp_path / "colors.json"
    source.write_bytes(payload)

    with pytest.raises(ValueError, match="INVALID_REQUEST"):
        _color_worker._color_response(str(source), "0" * 64)


def test_color_worker_passes_through_uncoded_native_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_arguments: object) -> None:
        raise RuntimeError("cannot create color context")

    monkeypatch.setattr(_color_worker, "convert_space_colors", fail)
    request = {
        "kind": "icc",
        "profile": "",
        "channels": 1,
        "parameters": [],
        "to_screen": True,
        "values": [],
    }
    source = tmp_path / "colors.json"
    source.write_text(json.dumps({"requests": [request]}))

    with pytest.raises(RuntimeError, match="color context"):
        _color_worker._color_response(str(source), "0" * 64)


def test_color_worker_main_writes_bounded_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = {
        "kind": "icc",
        "parameters": [],
        "profile": base64.b64encode(_icc(1)).decode("ascii"),
        "channels": 1,
        "to_screen": True,
        "values": [[1.0]],
    }
    source = tmp_path / "colors.json"
    source.write_text(json.dumps({"requests": [request]}))
    result = tmp_path / "result.json"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(
        sys, "argv", ["worker", str(source), "30", "0", str(1 << 20), digest, str(result)]
    )
    monkeypatch.setattr("nvert_native._worker._apply_cpu_limit", lambda _seconds: None)

    _color_worker.main()

    response = json.loads(result.read_text())
    assert response["status"] == "converted"
    assert response["results"][0]["values"][0][0] == pytest.approx(1.0, abs=1e-6)


def _icc_pdf(
    path: Path, content: bytes, profile: bytes, *, count: int = 3, extra: str = ""
) -> bytes:
    pdf = pikepdf.new()
    stream = pdf.make_stream(profile, N=count)
    if extra == "range":
        stream.Range = pikepdf.Array([0, 1, 0, 1, 0, 0.5])
    space = pikepdf.Array([pikepdf.Name.ICCBased, stream])
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(Cs1=space),
        ExtGState=pikepdf.Dictionary(
            Abs=pikepdf.Dictionary(RI=pikepdf.Name.AbsoluteColorimetric),
            Rel=pikepdf.Dictionary(RI=pikepdf.Name.RelativeColorimetric),
        ),
    )
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path.read_bytes()


def test_interpretation_reports_icc_profiles(tmp_path: Path) -> None:
    source = _icc_pdf(tmp_path / "input.pdf", b"/Cs1 cs 0.2 0.4 0.6 sc 0 0 5 5 re f 1 g", _icc(3))

    with open_isolated_document(source) as document:
        (page,) = document.interpret_pages([0])

    space, components, gray = page.color_ops
    assert space.family == components.family == "ICCBased"
    assert space.profile == components.profile
    assert space.profile is not None
    assert gray.profile is None
    assert page.blocker_count == 0


@pytest.mark.parametrize(
    ("count", "extra", "content"),
    [
        (2, "", b"/Cs1 cs 0 0 sc"),
        (3, "range", b"/Cs1 cs 0 0 0 sc"),
    ],
)
def test_interpretation_rejects_unqualified_icc_spaces(
    tmp_path: Path, count: int, extra: str, content: bytes
) -> None:
    path = tmp_path / "input.pdf"
    _icc_pdf(path, content, _icc(3), count=count, extra=extra)

    (page,) = interpret_document_pages(str(path), [0])

    assert page.blockers[0].code == "UNSUPPORTED_COLOR_SPACE"


@pytest.mark.parametrize(
    ("count", "extra", "content"),
    [
        (2, "", b"/Cs1 cs 0 0 sc 0 0 5 5 re f"),
        (3, "range", b"/Cs1 cs 0 0 0 sc 0 0 5 5 re f"),
    ],
)
def test_isolated_interpretation_blocks_unqualified_icc_spaces(
    tmp_path: Path, count: int, extra: str, content: bytes
) -> None:
    source = _icc_pdf(tmp_path / "input.pdf", content, _icc(3), count=count, extra=extra)

    with open_isolated_document(source) as document:
        (page,) = document.interpret_pages([0])

    assert {op.family for op in page.color_ops} == {"ICCBased"}
    assert all(op.profile is None for op in page.color_ops)
    assert page.blockers[0].code == "UNSUPPORTED_COLOR_SPACE"


@pytest.mark.parametrize(
    ("content", "intent"),
    [
        (b"/Cs1 cs /AbsoluteColorimetric ri 0 0 5 5 re f", "AbsoluteColorimetric"),
        (b"/Cs1 CS /Abs gs 0 0 m 5 5 l S", "AbsoluteColorimetric"),
        (b"/Cs1 cs /Abs gs /Rel gs 0 0 5 5 re f", "RelativeColorimetric"),
        (b"/Perceptual ri 0 0 5 5 re f", "Perceptual"),
        (b"/Cs1 cs 1 ri /Other ri 0 0 5 5 re f", "RelativeColorimetric"),
    ],
)
def test_paints_report_their_rendering_intent(tmp_path: Path, content: bytes, intent: str) -> None:
    source = _icc_pdf(tmp_path / "input.pdf", content, _icc(3))

    with open_isolated_document(source) as document:
        (page,) = document.interpret_pages([0])

    assert [paint.intent for paint in page.paints] == [intent]
    assert page.blocker_count == 0


@pytest.fixture(scope="module")
def icc_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    path = tmp_path_factory.mktemp("icc") / "input.pdf"
    _icc_pdf(path, b"/Cs1 cs 0.2 0.4 0.6 sc 0 0 5 5 re f 1 g", _icc(3))
    (page,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }


def _read(tmp_path: Path, response: dict[str, object]) -> isolated.IsolatedPage:
    result = tmp_path / "result.json"
    result.write_text(json.dumps(response))
    (page,) = isolated._read_interpretation(result, WorkerPolicy(), "0" * 64, (0,))
    return page


def _ops(response: dict[str, object]) -> list[dict[str, object]]:
    pages = response["pages"]
    assert isinstance(pages, list)
    page = pages[0]
    assert isinstance(page, dict)
    ops = page["color_ops"]
    assert isinstance(ops, list)
    return ops


def test_protocol_accepts_icc_profile_records(
    tmp_path: Path, icc_response: dict[str, object]
) -> None:
    page = _read(tmp_path, copy.deepcopy(icc_response))

    assert page.color_ops[0].profile == page.color_ops[1].profile


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (0, "profile_object", 0),
        (0, "profile_object", -1),
        (0, "profile_generation", "0"),
        (1, "profile_object", 99),
        (1, "family", "DeviceRGB"),
        (2, "profile_object", 7),
        (2, "profile_generation", 1),
    ],
)
def test_protocol_rejects_inconsistent_icc_records(
    tmp_path: Path, icc_response: dict[str, object], index: int, field: str, value: object
) -> None:
    response = copy.deepcopy(icc_response)
    _ops(response)[index][field] = value

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


_D65 = (0.95047, 1.0, 1.08883)
_SRGB_MATRIX = (0.4124, 0.2126, 0.0193, 0.3576, 0.7152, 0.1192, 0.1805, 0.0722, 0.9505)


def test_cie_spaces_convert_through_isolated_workers() -> None:
    calrgb = ColorRequest(
        b"",
        3,
        to_screen=True,
        values=((1.0, 1.0, 1.0),),
        kind="calrgb",
        parameters=(*_D65, 1.0, 1.0, 1.0, *_SRGB_MATRIX),
    )
    calgray = ColorRequest(
        b"", 1, to_screen=True, values=((1.0,),), kind="calgray", parameters=(*_D65, 2.2)
    )
    lab = ColorRequest(
        b"",
        3,
        to_screen=True,
        values=((100.0, 0.0, 0.0),),
        kind="lab",
        parameters=(*_D65, -100.0, 100.0, -100.0, 100.0),
    )
    bad = ColorRequest(
        b"", 1, to_screen=True, values=((1.0,),), kind="calgray", parameters=(1.0, 2.0, 1.0, 1.0)
    )

    rgb, gray, white, rejected = convert_colors_isolated([calrgb, calgray, lab, bad])

    assert rgb.values[0] == pytest.approx((1.0, 1.0, 1.0), abs=5e-4)
    assert gray.values[0] == pytest.approx((1.0,), abs=5e-4)
    assert white.values[0] == pytest.approx((1.0, 1.0, 1.0), abs=5e-4)
    assert rejected.rejection == "UNSUPPORTED_COLOR_SPACE: invalid white point"


@pytest.mark.parametrize(
    ("kind", "channels", "parameters"),
    [("hsv", 3, ()), ("calgray", 3, (*_D65, 1.0)), ("lab", 3, (1.0,)), ("icc", 1, (1.0,))],
)
def test_color_requests_validate_kinds(
    kind: str, channels: int, parameters: tuple[float, ...]
) -> None:
    with pytest.raises(ValueError, match="color space"):
        ColorRequest(b"", channels, to_screen=True, values=(), kind=kind, parameters=parameters)


@pytest.mark.parametrize(
    ("kind", "channels", "parameters"),
    [("hsv", 3, []), ("calgray", 3, [*_D65, 1.0]), ("lab", 3, [1.0])],
)
def test_space_binding_rejects_invalid_kinds(
    kind: str, channels: int, parameters: list[float]
) -> None:
    with pytest.raises(ValueError, match=r"color space|channel count"):
        convert_space_colors(kind, b"", channels, parameters, to_screen=True, values=[])


def _pattern_pdf(path: Path, paint_type: int, content: bytes) -> bytes:
    pdf = pikepdf.new()
    pattern = pdf.make_stream(
        b"0 0 1 1 re f" if paint_type == 2 else b"1 0 0 rg 0 0 1 1 re f",
        PatternType=1,
        PaintType=paint_type,
        TilingType=1,
        BBox=[0, 0, 1, 1],
        XStep=1,
        YStep=1,
        Resources=pikepdf.Dictionary(),
    )
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Resources = pikepdf.Dictionary(
        Pattern=pikepdf.Dictionary(P=pattern),
        ColorSpace=pikepdf.Dictionary(
            U=pikepdf.Array([pikepdf.Name.Pattern, pikepdf.Name.DeviceGray])
        ),
    )
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path.read_bytes()


@pytest.mark.parametrize(
    ("paint_type", "content", "kind", "protected"),
    [
        (1, b"/Pattern cs /P scn 0 0 5 5 re f", "pattern", False),
        (2, b"/U cs 0.5 /P scn 0 0 5 5 re f", "uncolored_pattern", True),
    ],
)
def test_pattern_cells_are_isolated_invocations(
    tmp_path: Path, paint_type: int, content: bytes, kind: str, protected: bool
) -> None:
    source = _pattern_pdf(tmp_path / "input.pdf", paint_type, content)

    with open_isolated_document(source) as document:
        (page,) = document.interpret_pages([0])

    assert [item.kind for item in page.invocations] == ["page", kind]
    assert page.invocations[1].protected is protected
    assert page.background.kind == "other"
    assert page.color_ops[1].family == "Pattern"
    assert page.color_ops[1].resource == b"/P"


def test_protocol_rejects_pattern_cells_with_another_caller(tmp_path: Path) -> None:
    path = tmp_path / "input.pdf"
    _pattern_pdf(path, 1, b"/Pattern cs /P scn 0 0 5 5 re f")
    (page,) = interpret_document_pages(str(path), [0])
    record = _interpret_worker._page_record(page)
    invocations = record["invocations"]
    assert isinstance(invocations, list)
    invocations[1]["caller_span"] = page.color_ops[1].operator_span
    response: dict[str, object] = {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [record],
    }

    with pytest.raises(NativeWorkerError, match="invoking operator"):
        _read(tmp_path, response)
