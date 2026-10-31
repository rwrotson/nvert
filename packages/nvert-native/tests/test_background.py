import copy
import json
from collections.abc import Callable
from pathlib import Path

import pikepdf
import pytest
from nvert_native import _interpret_worker, interpret_document_pages, isolated
from nvert_native.isolated import (
    IsolatedBackground,
    IsolatedClip,
    IsolatedImage,
    IsolatedPage,
    NativeWorkerError,
    WorkerPolicy,
    open_isolated_document,
)

_FORM_FIRST = b"q 2 0 0 2 0 0 cm /Fm Do Q q 10 0 0 10 0 0 cm /Im Do Q BT /F1 1 Tf (x) Tj ET"
_IMAGE_FIRST = b"q 10 0 0 10 0 0 cm /Im Do Q 0 0 1 1 re f"


def _make_pdf(path: Path, content: bytes) -> bytes:
    pdf = pikepdf.new()
    form = pdf.make_stream(
        b"0 0 5 5 re f",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 5, 5]),
    )
    image = pdf.make_stream(
        b"\xff",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1,
        Height=1,
        BitsPerComponent=8,
        ColorSpace=pikepdf.Name.DeviceGray,
    )
    page = pdf.add_blank_page(page_size=(10, 10))
    page.obj.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Fm=form, Im=image),
        Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Subtype=pikepdf.Name.Type1)),
    )
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path.read_bytes()


def _response(path: Path, content: bytes) -> dict[str, object]:
    _make_pdf(path, content)
    (page,) = interpret_document_pages(str(path), [0])
    return {
        "status": "interpreted",
        "input_sha256": "0" * 64,
        "pages": [_interpret_worker._page_record(page)],
    }


@pytest.fixture(scope="module")
def form_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    return _response(tmp_path_factory.mktemp("background") / "form.pdf", _FORM_FIRST)


@pytest.fixture(scope="module")
def image_response(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    return _response(tmp_path_factory.mktemp("background") / "image.pdf", _IMAGE_FIRST)


def _page(response: dict[str, object]) -> dict[str, object]:
    pages = response["pages"]
    assert isinstance(pages, list)
    page = pages[0]
    assert isinstance(page, dict)
    return page


def _read(tmp_path: Path, response: dict[str, object]) -> IsolatedPage:
    result = tmp_path / "result.json"
    result.write_text(json.dumps(response))
    (page,) = isolated._read_interpretation(result, WorkerPolicy(), "0" * 64, (0,))
    return page


def test_isolated_interpretation_reports_background_facts(tmp_path: Path) -> None:
    path = tmp_path / "input.pdf"
    source = _make_pdf(path, _FORM_FIRST)
    with pikepdf.open(path) as pdf:
        image_number, image_generation = pdf.pages[0].Resources.XObject.Im.objgen

    with open_isolated_document(source) as document:
        (page,) = document.interpret_pages([0])

    assert page.background == IsolatedBackground(
        kind="path_fill",
        paint=0,
        geometry_known=True,
        ctm=(2.0, 0.0, 0.0, 2.0, 0.0, 0.0),
        single_rect=True,
        rect=(0.0, 0.0, 5.0, 5.0),
        clips=(IsolatedClip((2.0, 0.0, 0.0, 2.0, 0.0, 0.0), (0.0, 0.0, 5.0, 5.0)),),
    )
    assert page.paints[0].bbox == (0.0, 0.0, 10.0, 10.0)
    assert page.paints[1].bbox is None
    (image,) = page.images
    assert image == IsolatedImage(
        instruction=image.instruction,
        operator_span=image.operator_span,
        invocation=0,
        object_number=image_number,
        generation=image_generation,
        resource=b"/Im",
        bbox=(0.0, 0.0, 10.0, 10.0),
        ctm=(10.0, 0.0, 0.0, 10.0, 0.0, 0.0),
        opaque=True,
        canvas_cover_eligible=True,
    )
    assert page.spans[image.operator_span].raw == b"Do"
    assert image.instruction > page.paints[0].instruction


@pytest.mark.parametrize("field", ["object_number", "resource"])
def test_protocol_rejects_invalid_image_identity(
    tmp_path: Path, image_response: dict[str, object], field: str
) -> None:
    response = copy.deepcopy(image_response)
    images = _page(response)["images"]
    assert isinstance(images, list)
    image = images[0]
    assert isinstance(image, dict)
    image[field] = 0 if field == "object_number" else ""

    with pytest.raises(NativeWorkerError, match="invalid worker"):
        _read(tmp_path, response)


def test_image_before_any_paint_is_another_mark(
    tmp_path: Path, image_response: dict[str, object]
) -> None:
    page = _read(tmp_path, copy.deepcopy(image_response))

    assert page.background.kind == "other"
    assert page.background.paint == -1
    assert page.background.geometry_known


def test_page_with_only_an_image_is_another_mark(tmp_path: Path) -> None:
    response = _response(tmp_path / "input.pdf", b"/Im Do")

    page = _read(tmp_path, response)

    assert page.background.kind == "other"
    assert not page.paints


Mutation = Callable[[dict[str, object]], None]


def _background(field: str, value: object) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        background = _page(response)["background"]
        assert isinstance(background, dict)
        background[field] = value

    return mutate


def _unknown_geometry(response: dict[str, object]) -> None:
    background = _page(response)["background"]
    assert isinstance(background, dict)
    background.update(geometry_known=False, single_rect=False, rect=[0, 0, 0, 0])


def _record(name: str, field: str, value: object, index: int = 0) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        records = _page(response)[name]
        assert isinstance(records, list)
        records[index][field] = value

    return mutate


def _page_field(field: str, value: object) -> Mutation:
    def mutate(response: dict[str, object]) -> None:
        _page(response)[field] = value

    return mutate


def _drop_background_field(response: dict[str, object]) -> None:
    background = _page(response)["background"]
    assert isinstance(background, dict)
    del background["grouped"]


@pytest.mark.parametrize(
    "mutate",
    [
        _page_field("background", []),
        _drop_background_field,
        _background("extra", 1),
        _background("kind", "other"),
        _background("kind", "none"),
        _background("kind", "image"),
        _background("paint", 1),
        _background("paint", -1),
        _background("paint", -2),
        _background("geometry_known", 1),
        _background("geometry_known", value=False),
        _background("single_rect", value=False),
        _background("ctm", [1, 0, 0, 1, 0]),
        _background("ctm", [True, 0, 0, 1, 0, 0]),
        _background("ctm", [float("nan"), 0, 0, 1, 0, 0]),
        _background("ctm", "identity"),
        _background("rect", [0, 0, 5, float("inf")]),
        _background("clips", {}),
        _background("clips", [{"matrix": [1, 0, 0, 1, 0, 0], "box": [5, 5, 0, 0]}]),
        _background("clips", [{"matrix": [1, 0, 0, 1, 0, 0]}]),
        _unknown_geometry,
        _record("paints", "bbox", [10, 10, 0, 0]),
        _record("paints", "has_bbox", value=False),
        _record("paints", "has_bbox", "yes"),
        _record("paints", "has_bbox", value=True, index=1),
        _record("images", "operator_span", 0),
        _record("images", "invocation", 9),
        _record("images", "invocation", 1),
        _record("images", "instruction", -1),
        _record("images", "opaque", 1),
        _record("images", "canvas_cover_eligible", 1),
        _record("images", "ctm", [1, 0, 0, 1, 0, 0]),
        _record("images", "ctm", [1, 0, 0, 1, 0]),
        _record("images", "bbox", [0, 0, 1]),
        _page_field("images", []),
        _page_field("images", "x"),
    ],
)
def test_protocol_rejects_inconsistent_background_records(
    tmp_path: Path, form_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(form_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


@pytest.mark.parametrize(
    "mutate",
    [
        _background("kind", "path_fill"),
        _background("paint", 0),
        _record("images", "instruction", 99),
    ],
)
def test_protocol_rejects_a_paint_candidate_after_an_image(
    tmp_path: Path, image_response: dict[str, object], mutate: Mutation
) -> None:
    response = copy.deepcopy(image_response)
    mutate(response)

    with pytest.raises(NativeWorkerError) as error:
        _read(tmp_path, response)

    assert error.value.code == "WORKER_PROTOCOL"


def test_protocol_rejects_duplicate_image_instructions(
    tmp_path: Path, form_response: dict[str, object]
) -> None:
    response = copy.deepcopy(form_response)
    images = _page(response)["images"]
    assert isinstance(images, list)
    images.append(dict(images[0]))
    _page(response)["images_skipped"] = 2

    with pytest.raises(NativeWorkerError, match="image placements"):
        _read(tmp_path, response)
