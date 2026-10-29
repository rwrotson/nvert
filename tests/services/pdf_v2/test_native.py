from collections.abc import Callable
from dataclasses import replace
from io import BytesIO

import pikepdf
import pytest

from nvert.services.pdf_v2 import RejectionCode, TransformPolicy, inspect_bytes, native
from nvert.services.pdf_v2.errors import InspectionError

type Build = Callable[..., bytes]


@pytest.mark.parametrize(
    ("native_code", "expected"),
    [
        ("MALFORMED_INPUT", RejectionCode.MALFORMED_INPUT),
        ("RESOURCE_LIMIT", RejectionCode.RESOURCE_LIMIT),
        ("UNSUPPORTED_FILTER", RejectionCode.UNSUPPORTED_FILTER),
        ("SOURCE_CHANGED", RejectionCode.SOURCE_CHANGED),
        ("INPUT_IO", RejectionCode.INPUT_IO),
        ("WORKER_TIMEOUT", RejectionCode.RESOURCE_LIMIT),
        ("WORKER_RSS_LIMIT", RejectionCode.RESOURCE_LIMIT),
        ("RESULT_LIMIT", RejectionCode.RESOURCE_LIMIT),
        ("NATIVE_CRASH", RejectionCode.NATIVE_WORKER_FAILED),
        ("WORKER_PROTOCOL", RejectionCode.NATIVE_WORKER_FAILED),
        ("INVALID_REQUEST", RejectionCode.NATIVE_WORKER_FAILED),
    ],
)
def test_native_worker_codes_map_to_rejections(native_code: str, expected: RejectionCode) -> None:
    assert native.rejection_code(native_code) == expected


def test_interpretation_matches_the_inventory(content_pdf: Build) -> None:
    source = content_pdf(pages=((b"0.5 g 0 0 1 1 re f",), (b"",)))
    inventory = inspect_bytes(source)

    result = native.interpret_document(source, inventory, TransformPolicy())

    assert [page.page_index for page in result.pages] == [0, 1]
    assert result.pages[0].paints[0].fill_source == 0
    assert result.pages[1].spans == ()
    assert result.qpdf_version == "12.4.2"
    assert result.lcms_version > 0


def test_interpretation_rejects_another_snapshot(content_pdf: Build) -> None:
    inventory = inspect_bytes(content_pdf(b"0 g"))

    with pytest.raises(InspectionError) as error:
        native.interpret_document(content_pdf(b"1 g"), inventory, TransformPolicy())

    assert error.value.code == RejectionCode.SOURCE_CHANGED


def test_interpretation_reports_native_limits(content_pdf: Build) -> None:
    source = content_pdf(b"0 g " * 100)
    inventory = inspect_bytes(source)
    policy = TransformPolicy()
    small = replace(policy, inspection=replace(policy.inspection, max_page_content_bytes=16))

    with pytest.raises(InspectionError) as error:
        native.interpret_document(source, inventory, small)

    assert error.value.code == RejectionCode.RESOURCE_LIMIT


def test_interpretation_rejects_page_count_disagreement(content_pdf: Build) -> None:
    source = content_pdf(b"0 g")
    wrong = replace(inspect_bytes(source), page_count=2)

    with pytest.raises(InspectionError) as error:
        native.interpret_document(source, wrong, TransformPolicy())

    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_interpretation_rejects_uninventoried_invocations(content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        form = pdf.make_stream(b"0 g", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fm=form))

    source = content_pdf(b"/Fm Do", resources=resources)
    inventory = inspect_bytes(source)

    result = native.interpret_document(source, inventory, TransformPolicy())
    with pytest.raises(InspectionError) as error:
        native.interpret_document(
            source, replace(inventory, resource_streams=()), TransformPolicy()
        )

    assert [item.kind for item in result.pages[0].invocations] == ["page", "form"]
    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT


def test_interpretation_rejects_appearances_the_inventory_lacks(content_pdf: Build) -> None:
    pdf = pikepdf.open(BytesIO(content_pdf(b"")))
    appearance = pdf.make_stream(b"0 g 0 0 1 1 re f", BBox=pikepdf.Array([0, 0, 1, 1]))
    pdf.pages[0].obj.Annots = pikepdf.Array(
        [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Subtype=pikepdf.Name.Square,
                    Rect=pikepdf.Array([0, 0, 1, 1]),
                    AP=pikepdf.Dictionary(N=appearance),
                )
            )
        ]
    )
    output = BytesIO()
    pdf.save(output)
    source = output.getvalue()
    inventory = inspect_bytes(source)
    page = inventory.page_annotations[0]
    bare = replace(page, annotations=(replace(page.annotations[0], appearances=()),))

    result = native.interpret_document(source, inventory, TransformPolicy())
    with pytest.raises(InspectionError) as error:
        native.interpret_document(
            source, replace(inventory, page_annotations=(bare,)), TransformPolicy()
        )

    assert [item.kind for item in result.pages[0].invocations] == ["page", "appearance"]
    assert error.value.code == RejectionCode.PARSER_DISAGREEMENT
