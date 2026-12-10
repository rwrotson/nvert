import base64
import sys
from typing import Final

from nvert_native import (
    BackgroundCandidate,
    InterpretPolicy,
    PageInterpretation,
    ScanPolicy,
    interpret_document_pages,
)
from nvert_native._worker import run_bounded

# Native errors that already start with a stable rejection code.
_CODED_PREFIXES: Final[tuple[str, ...]] = (
    "RESOURCE_LIMIT:",
    "MALFORMED_INPUT:",
    "UNSUPPORTED_FILTER:",
)


def _background_record(candidate: BackgroundCandidate) -> dict[str, object]:
    return {
        "kind": candidate.kind,
        "paint": candidate.paint,
        "geometry_known": candidate.geometry_known,
        "ctm": list(candidate.ctm),
        "single_rect": candidate.single_rect,
        "rect": list(candidate.rect),
        "clips": [{"matrix": list(clip.matrix), "box": list(clip.box)} for clip in candidate.clips],
        "clipped": candidate.clipped,
        "transparent": candidate.transparent,
        "optional": candidate.optional,
        "grouped": candidate.grouped,
    }


def _page_record(page: PageInterpretation) -> dict[str, object]:
    return {
        "page_index": page.page_index,
        "spans": [
            {
                "object_number": span.object_number,
                "generation": span.generation,
                "offset": span.offset,
                "length": span.length,
                "kind": span.kind,
                "raw": base64.b64encode(span.raw).decode("ascii"),
            }
            for span in page.spans
        ],
        "invocations": [
            {
                "kind": invocation.kind,
                "parent": invocation.parent,
                "object_number": invocation.object_number,
                "generation": invocation.generation,
                "resource": base64.b64encode(invocation.resource).decode("ascii"),
                "caller_span": invocation.caller_span,
                "first_span": invocation.first_span,
                "span_count": invocation.span_count,
                "depth": invocation.depth,
            }
            for invocation in page.invocations
        ],
        "color_ops": [
            {
                "instruction": op.instruction,
                "target": op.target,
                "op": op.op,
                "family": op.family,
                "resource": base64.b64encode(op.resource).decode("ascii"),
                "operand_spans": op.operand_spans,
                "first_span": op.first_span,
                "operator_span": op.operator_span,
                "space_source": op.space_source,
                "invocation": op.invocation,
                "profile_object": op.profile_object,
                "profile_generation": op.profile_generation,
            }
            for op in page.color_ops
        ],
        "paints": [
            {
                "instruction": paint.instruction,
                "kind": paint.kind,
                "render_mode": paint.render_mode,
                "intent": paint.intent,
                "fill_overprint": paint.fill_overprint,
                "stroke_overprint": paint.stroke_overprint,
                "transfer_function": paint.transfer_function,
                "uses_fill": paint.uses_fill,
                "uses_stroke": paint.uses_stroke,
                "fill_source": paint.fill_source,
                "stroke_source": paint.stroke_source,
                "start_span": paint.start_span,
                "operator_span": paint.operator_span,
                "invocation": paint.invocation,
                "has_bbox": paint.has_bbox,
                "bbox": list(paint.bbox),
            }
            for paint in page.paints
        ],
        "text_coverage": [
            {
                "operator_span": use.operator_span,
                "invocation": use.invocation,
                "axis": use.axis,
                "extent": [use.extent],
            }
            for use in page.text_coverage
        ],
        "shadings": [
            {
                "instruction": use.instruction,
                "kind": use.kind,
                "resource": base64.b64encode(use.resource).decode("ascii"),
                "shading_object": use.shading_object,
                "shading_generation": use.shading_generation,
                "pattern_object": use.pattern_object,
                "pattern_generation": use.pattern_generation,
                "operator_span": use.operator_span,
                "invocation": use.invocation,
                "intent": use.intent,
                "overprint": use.overprint,
                "transparent": use.transparent,
                "transfer_function": use.transfer_function,
                "protected_role": use.protected_role,
                "has_bbox": use.has_bbox,
                "bbox": list(use.bbox),
            }
            for use in page.shadings
        ],
        "blends": [
            {
                "instruction": use.instruction,
                "resource": base64.b64encode(use.resource).decode("ascii"),
                "state_object": use.state_object,
                "state_generation": use.state_generation,
                "modes": list(use.modes),
                "operator_span": use.operator_span,
                "invocation": use.invocation,
                "protected_role": use.protected_role,
            }
            for use in page.blends
        ],
        "blockers": [
            {"code": blocker.code, "span": blocker.span, "message": blocker.message}
            for blocker in page.blockers
        ],
        "blocker_count": page.blocker_count,
        "images_skipped": page.images_skipped,
        "graphics_state_uses": page.graphics_state_uses,
        "background": _background_record(page.background),
        "images": [
            {
                "instruction": image.instruction,
                "operator_span": image.operator_span,
                "invocation": image.invocation,
                "object_number": image.object_number,
                "generation": image.generation,
                "resource": base64.b64encode(image.resource).decode("ascii"),
                "has_bbox": image.has_bbox,
                "bbox": list(image.bbox),
                "ctm": list(image.ctm),
                "opaque": image.opaque,
                "canvas_cover_eligible": image.canvas_cover_eligible,
                "transfer_function": image.transfer_function,
            }
            for image in page.images
        ],
    }


def _interpret_response(
    path: str, pages: list[int], policy: InterpretPolicy, input_sha256: str
) -> dict[str, object]:
    try:
        interpreted = interpret_document_pages(path, pages, policy)
    except ValueError as error:
        raise ValueError(f"INVALID_REQUEST: {error}") from error
    except RuntimeError as error:
        if str(error).startswith(_CODED_PREFIXES):
            raise
        # qpdf reports parse failures with its own message format.
        raise RuntimeError("MALFORMED_INPUT: native reader rejected the PDF") from error
    return {
        "status": "interpreted",
        "input_sha256": input_sha256,
        "pages": [_page_record(page) for page in interpreted],
    }


def main() -> None:
    """Interpret a chunk of pages from positional arguments."""
    (
        path,
        pages,
        decoded,
        tokens,
        streams,
        stack_depth,
        operands,
        form_depth,
        invocations,
        cpu_limit,
        memory_limit,
        result_limit,
        expected_sha256,
        result_path,
    ) = sys.argv[1:]
    page_indexes = [int(page) for page in pages.split(",")]
    policy = InterpretPolicy(
        ScanPolicy(int(decoded), int(tokens), int(streams)),
        int(stack_depth),
        int(operands),
        int(form_depth),
        int(invocations),
    )
    run_bounded(
        path,
        expected_sha256,
        (int(cpu_limit), int(memory_limit), int(result_limit)),
        result_path,
        lambda digest: _interpret_response(path, page_indexes, policy, digest),
    )


if __name__ == "__main__":
    main()
