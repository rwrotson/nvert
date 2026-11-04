import hashlib
import zlib
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from nvert.services.pdf import (
    Invert,
    ObjectRef,
    RejectionCode,
    TransformPolicy,
    apply_transform,
    inspect_document,
    plan_bytes,
    verify_transform,
)
from nvert.services.pdf.errors import InspectionError, WriterError
from nvert.services.pdf.inline_syntax import scan_inline_images
from nvert.services.pdf.publish import publish_comment_probe
from nvert.services.pdf.writer import append_content_batch_revision

type Build = Callable[..., bytes]


def _published(tmp_path: Path, source: bytes, operation: Invert | None = None) -> bytes:
    path = tmp_path / "source.pdf"
    path.write_bytes(source)
    plan = plan_bytes(source, operation or Invert())
    assert not plan.rejected, plan.blockers
    result = apply_transform(path, plan, tmp_path / "output.pdf")
    assert result.status == "complete"
    return (tmp_path / "output.pdf").read_bytes()


def _saved(pdf: pikepdf.Pdf) -> bytes:
    output = BytesIO()
    pdf.save(output)
    return output.getvalue()


def _raw_pdf(*objects: bytes) -> bytes:
    """Write numbered objects and a classic xref table without normalizing their syntax."""
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return data + b"trailer\n<< /Root 1 0 R /Size %d >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )


def _stream(dictionary: bytes, data: bytes) -> bytes:
    return b"<< %s /Length %d >>\nstream\n%s\nendstream" % (dictionary, len(data), data)


def test_form_boxes_with_indirect_numbers_keep_a_proven_background(tmp_path: Path) -> None:
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 50] /Contents 4 0 R"
        b" /Resources << /XObject << /Fm 5 0 R >> >> >>",
        _stream(b"", b"/Fm Do 0.2 g 10 10 20 20 re f"),
        _stream(
            b"/Type /XObject /Subtype /Form /BBox [0 0 200 6 0 R] /Matrix [1 0 0 1 0 0]",
            b"0.5 g 0 88 521 -88 re f",
        ),
        b"50",
    )

    plan = plan_bytes(source, Invert())

    assert plan.canvases == ()
    _published(tmp_path, source)


def test_page_entries_may_reference_another_updated_page(tmp_path: Path) -> None:
    with pikepdf.new() as pdf:
        first = pdf.add_blank_page(page_size=(10, 10))
        second = pdf.add_blank_page(page_size=(10, 10))
        for page in (first, second):
            page.obj.Contents = pdf.make_stream(b"0.2 g 1 1 2 2 re f")
        first.obj.OtherPage = second.obj
        source = _saved(pdf)

    output = _published(tmp_path, source)

    with pikepdf.open(BytesIO(output)) as pdf:
        assert pdf.pages[0].obj.OtherPage.objgen == pdf.pages[1].obj.objgen


def test_shading_entries_may_be_indirect(tmp_path: Path, content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        shading = pdf.make_indirect(
            pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceGray,
                Coords=[0, 0, 1, 0],
                BBox=pdf.make_indirect(pikepdf.Array([0, 0, 1, 1])),
                Function=pdf.make_indirect(
                    pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0.2], C1=[0.8], N=1)
                ),
            )
        )
        return pikepdf.Dictionary(Shading=pikepdf.Dictionary(S0=shading))

    _published(tmp_path, content_pdf(b"/S0 sh", resources=resources), Invert(canvas="preserve"))


def test_indirect_javascript_actions_block_annotation_colors(content_pdf: Build) -> None:
    with pikepdf.open(BytesIO(content_pdf(b"0.2 g 1 1 2 2 re f"))) as pdf:
        action = pdf.make_indirect(
            pikepdf.Dictionary(
                S=pikepdf.Name.JavaScript, JS=pikepdf.String("event.target.fillColor = color.red;")
            )
        )
        link = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name.Link,
            Rect=[0, 0, 1, 1],
            C=[1, 1, 0],
            A=action,
        )
        pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(link)])
        source = _saved(pdf)

    plan = plan_bytes(source, Invert())

    assert RejectionCode.UNSUPPORTED_ANNOTATION_COLOR in {item.code for item in plan.blockers}


@pytest.mark.parametrize(("depth", "accepted"), [(b"1", True), (b"8", False)])
def test_inline_stencils_may_state_only_one_bit(depth: bytes, accepted: bool) -> None:
    content = b"BI /IM true /W 8 /H 1 /BPC " + depth + b" ID \x0f EI"

    if accepted:
        assert scan_inline_images(content)[0].stencil
    else:
        with pytest.raises(ValueError, match="stencil has color parameters"):
            scan_inline_images(content)


@pytest.mark.parametrize(
    "header",
    [
        b"/IM true /W 8 /H 1 /BPC 1",
        b"/W 8 /H 1 /BPC 1 /IM true",
        b"/W 1 /H 1 /CS /G /BPC 8 /I true",
    ],
)
def test_planned_inline_images_accept_stated_stencil_depths_and_interpolation(
    tmp_path: Path, content_pdf: Build, header: bytes
) -> None:
    source = content_pdf(b"0.2 g 0 0 1 1 re f q 10 0 0 10 0 0 cm BI " + header + b" ID \x0f EI Q")

    output = _published(tmp_path, source, Invert(canvas="preserve"))

    with pikepdf.open(BytesIO(output)) as pdf:
        content = b"".join(item.read_bytes() for item in pdf.pages[0].obj.Contents)
        assert content.startswith(b"0.8 g ")
        assert b"BI " + header + b" ID" in content


@pytest.mark.parametrize("value", [b"1", b"/True"])
def test_inline_interpolation_must_be_a_boolean(value: bytes) -> None:
    with pytest.raises(ValueError, match="parameters are unsupported"):
        scan_inline_images(b"BI /W 1 /H 1 /CS /G /BPC 8 /I " + value + b" ID x EI")


def test_xref_offsets_may_point_at_whitespace_before_an_object(tmp_path: Path) -> None:
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 4 0 R >>",
        _stream(b"", b"0.2 g 0 0 50 50 re f"),
    )
    # Some writers record the end-of-line before each object header as its offset.
    head, xref = source.split(b"xref\n", 1)
    entries = [
        b"%010d 00000 n " % (int(line[:10]) - 1) if line.endswith(b" n ") else line
        for line in xref.split(b"\n")
    ]
    source = head + b"xref\n" + b"\n".join(entries)

    output = _published(tmp_path, source, Invert(canvas="preserve"))

    with pikepdf.open(BytesIO(output)) as pdf:
        assert pdf.pages[0].Contents.read_bytes() == b"0.8 g 0 0 50 50 re f"


def test_unused_forms_need_not_contain_content_syntax(tmp_path: Path, content_pdf: Build) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        unused = pdf.make_stream(
            b"\xabu\xc0}L\xb5\x04\x00",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=[0, 0, 1, 1],
        )
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Unused=unused))

    _published(tmp_path, content_pdf(b"0.2 g 1 1 2 2 re f", resources=resources))


def test_unused_form_with_invalid_filter_does_not_block_publication(
    tmp_path: Path, content_pdf: Build
) -> None:
    def resources(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        unused = pdf.make_stream(
            b"not zlib data",
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=[0, 0, 1, 1],
        )
        unused.Filter = pikepdf.Name.FlateDecode
        return pikepdf.Dictionary(XObject=pikepdf.Dictionary(Unused=unused))

    source = content_pdf(b"0.2 g 1 1 2 2 re f", resources=resources)
    _published(tmp_path, source, Invert(canvas="preserve"))

    invoked = content_pdf(b"/Unused Do", resources=resources)
    with pytest.raises(InspectionError, match="UNSUPPORTED_FILTER"):
        plan_bytes(invoked, Invert(canvas="preserve"))


def test_table_trailers_keep_cross_reference_stream_keys(
    tmp_path: Path, content_pdf: Build
) -> None:
    original = content_pdf(b"0.2 g 1 1 2 2 re f")
    head, tail = original.rsplit(b"trailer", 1)
    source = (
        head + b"trailer" + tail.replace(b"<<", b"<< /Type /XRef /DecodeParms << /Columns 7 >>", 1)
    )
    with pikepdf.open(BytesIO(source)) as pdf:
        page = ObjectRef(*pdf.pages[0].obj.Contents[0].objgen)
    path = tmp_path / "source.pdf"
    path.write_bytes(source)

    publish_comment_probe(path, tmp_path / "comment.pdf", hashlib.sha256(source).hexdigest(), page)

    output = (tmp_path / "comment.pdf").read_bytes()
    trailer = output.rsplit(b"trailer", 1)[1]
    assert b"/Type /XRef" in trailer
    assert b"/DecodeParms" in trailer


def test_sources_that_qpdf_cannot_open_are_rejected_before_writing(
    tmp_path: Path, content_pdf: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = content_pdf(b"0.2 g 1 1 2 2 re f")
    with pikepdf.open(BytesIO(source)) as pdf:
        page = ObjectRef(*pdf.pages[0].obj.Contents[0].objgen)
    path = tmp_path / "source.pdf"
    path.write_bytes(source)

    def unreadable(*_args: object, **_kwargs: object) -> pikepdf.Pdf:
        raise pikepdf.PdfError("unable to find page tree")

    monkeypatch.setattr(pikepdf, "open", unreadable)
    with pytest.raises(WriterError) as error:
        publish_comment_probe(
            path, tmp_path / "comment.pdf", hashlib.sha256(source).hexdigest(), page
        )

    assert error.value.code == RejectionCode.MALFORMED_INPUT
    assert not (tmp_path / "comment.pdf").exists()


def test_pages_may_inherit_boxes_from_the_page_tree(tmp_path: Path) -> None:
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 20 20] >>",
        b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>",
        _stream(b"", b"0.2 g 1 1 2 2 re f"),
    )

    assert plan_bytes(source, Invert()).canvases
    output = _published(tmp_path, source)

    with pikepdf.open(BytesIO(output)) as pdf:
        assert list(pdf.pages[0].mediabox) == [0, 0, 20, 20]


def test_icc_spaces_with_unbounded_ranges_are_unsupported() -> None:
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 20 20] /Contents 4 0 R"
        b" /Resources << /ColorSpace << /Cs1 [/ICCBased 5 0 R] >> >> >>",
        _stream(b"", b"/Cs1 cs 0.5 sc 1 1 2 2 re f"),
        _stream(b"/N 1 /Range [-2147483648 2147483647]", b"profile"),
    )

    plan = plan_bytes(source, Invert())

    assert RejectionCode.UNSUPPORTED_COLOR_SPACE in {item.code for item in plan.blockers}


@pytest.mark.parametrize("pages", [None, (0,)])
def test_streams_that_only_libqpdf_recovers_are_rejected_before_writing(
    pages: tuple[int, ...] | None,
) -> None:
    # A sync flush without a final block: every operator decodes, but the stream never ends.
    compressor = zlib.compressobj()
    truncated = compressor.compress(b"0 0 1 rg 0 0 50 50 re f\n")
    truncated += compressor.flush(zlib.Z_SYNC_FLUSH)
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents %d 0 R >>"
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        page % 5,
        page % 6,
        _stream(b"", b"0 0 1 rg 0 0 50 50 re f"),
        _stream(b"/Filter /FlateDecode", truncated),
    )
    with pytest.raises(InspectionError, match="incomplete Flate data") as raised:
        plan_bytes(source, Invert(), TransformPolicy(pages=pages))
    assert raised.value.code is RejectionCode.MALFORMED_INPUT


def test_inline_images_in_named_device_spaces_can_be_recolored(
    tmp_path: Path, content_pdf: Build
) -> None:
    def resources(_pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
        return pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(R1=pikepdf.Name.DeviceRGB))

    content = (
        b"0.2 g 0 0 1 1 re f q 10 0 0 10 0 0 cm BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 102030> EI Q"
    )
    source = content_pdf(content, resources=resources)

    output = _published(tmp_path, source, Invert(canvas="preserve"))
    with pikepdf.open(BytesIO(output)) as pdf:
        published = b"".join(item.read_bytes() for item in pdf.pages[0].obj.Contents)
    assert published == content.replace(b"0.2 g", b"0.8 g", 1)

    recolor = plan_bytes(source, Invert(canvas="preserve"), TransformPolicy(images="recolor"))
    assert not recolor.rejected, recolor.blockers
    candidate = append_content_batch_revision(source, recolor.input_sha256, recolor.revisions)
    verify_transform(source, candidate, recolor)
    with pikepdf.open(BytesIO(candidate)) as pdf:
        published = b"".join(item.read_bytes() for item in pdf.pages[0].obj.Contents)
    assert b"EFDFCF>" in published


def _one_page() -> bytes:
    return _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 4 0 R >>",
        _stream(b"", b"0.2 g 0 0 50 50 re f"),
    )


def _inspects(tmp_path: Path, data: bytes) -> bool:
    path = tmp_path / "input.pdf"
    path.write_bytes(data)
    try:
        inspect_document(path)
    except InspectionError as error:
        code = error.code
    else:
        return True
    assert code is RejectionCode.MALFORMED_INPUT
    return False


def test_dead_entry_zero_generation_is_accepted_only_for_object_zero(tmp_path: Path) -> None:
    data = _one_page()
    assert data.count(b"0000000000 65535 f") == 1

    assert _inspects(tmp_path, data.replace(b"0000000000 65535 f", b"0000000000 65536 f"))
    first = data.index(b" 00000 n ")
    other = data[: first - 10] + data[first - 10 : first] + b" 65536 n " + data[first + 9 :]
    assert not _inspects(tmp_path, other)
    _published(tmp_path, data.replace(b"0000000000 65535 f", b"0000000000 65536 f"))


@pytest.mark.parametrize(("header", "effective"), [(b"%PDF-1.9", "1.7"), (b"%PDF-2.9", "2.0")])
def test_undefined_header_versions_read_as_the_latest_known(
    tmp_path: Path, header: bytes, effective: str
) -> None:
    path = tmp_path / "input.pdf"
    path.write_bytes(header + _one_page()[len(header) :])

    assert inspect_document(path).effective_version == effective


def test_garbage_header_versions_stay_rejected(tmp_path: Path) -> None:
    assert not _inspects(tmp_path, b"%PDF-x.4" + _one_page()[8:])


@pytest.mark.parametrize("ending", [b"", b"%EOF\n", b"EOF\n", b"%\n"])
def test_a_missing_or_misspelled_eof_marker_is_accepted(tmp_path: Path, ending: bytes) -> None:
    data = _one_page()
    assert data.endswith(b"%%EOF\n")

    _published(tmp_path, data[: -len(b"%%EOF\n")] + ending)


def test_a_truncated_file_stays_rejected(tmp_path: Path) -> None:
    data = _one_page()

    assert not _inspects(tmp_path, data[: data.rindex(b"startxref")])


def test_short_appended_web_pages_are_accepted_but_object_fragments_are_not(tmp_path: Path) -> None:
    data = _one_page()
    page = b"<!DOCTYPE html><html><p>An object of interest streams here.</p></html>\n" * 10

    assert len(page) < 1024
    _published(tmp_path, data + page)
    assert not _inspects(tmp_path, data + b"\r\n12 0 obj\r<< /S /GoTo >>\rendobj\r")
    # qpdf finds startxref only in the last kilobyte, so a longer tail stays rejected.
    assert not _inspects(tmp_path, data + page * 2)


def test_later_revisions_may_free_objects_for_generation_zero(tmp_path: Path) -> None:
    data = _one_page()
    previous = data.rindex(b"\nxref") + 1
    section = len(data)
    update = (
        b"xref\n0 1\n0000000000 65535 f \n5 1\n0000000000 00000 f \n"
        b"trailer\n<< /Root 1 0 R /Size 6 /Prev %d >>\nstartxref\n%d\n%%%%EOF\n"
        % (previous, section)
    )

    _published(tmp_path, data + update)


def _with_annotations(annotations: bytes) -> bytes:
    return _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 4 0 R /Annots ["
        + annotations
        + b"] >>",
        _stream(b"", b"0.2 g 0 0 50 50 re f"),
        _stream(b"/Type /XObject /Subtype /Form /BBox [0 0 10 10]", b"0.2 g 0 0 10 10 re f"),
    )


def test_direct_links_that_draw_nothing_are_left_in_place(tmp_path: Path) -> None:
    link = b"<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] /Border [0 0 0] >>"
    source = _with_annotations(link)

    output = _published(tmp_path, source, Invert(canvas="preserve"))

    with pikepdf.open(BytesIO(output)) as pdf:
        assert pdf.pages[0].Annots[0].Subtype == pikepdf.Name.Link


def test_direct_annotations_that_could_draw_stay_rejected(tmp_path: Path) -> None:
    circle = b"<< /Type /Annot /Subtype /Circle /Rect [0 0 10 10] /AP << /N 5 0 R >> >>"

    assert not _inspects(tmp_path, _with_annotations(circle))


def test_appearance_states_that_name_no_stream_are_skipped(tmp_path: Path) -> None:
    widget = (
        b"<< /Type /Annot /Subtype /Square /Rect [0 0 10 10] /AS /On"
        b" /AP << /N << /On 5 0 R /Off /null >> >> >>"
    )
    source = _raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Contents 4 0 R /Annots [6 0 R] >>",
        _stream(b"", b"0.2 g 0 0 50 50 re f"),
        _stream(b"/Type /XObject /Subtype /Form /BBox [0 0 10 10]", b"0.2 g 0 0 10 10 re f"),
        widget,
    )

    output = _published(tmp_path, source, Invert(canvas="preserve"))

    with pikepdf.open(BytesIO(output)) as pdf:
        assert pdf.pages[0].Annots[0].AP.N.On.read_bytes() == b"0.8 g 0 0 10 10 re f"
