import hashlib
import json
import os
from contextlib import ExitStack
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from nvert.services.pdf.errors import (
    PdfError,
    PublicationError,
    RejectionCode,
    VerificationError,
)
from nvert.services.pdf.operations import (
    Background,
    ColorOperation,
    Invert,
    Replace,
    SetColor,
    TransformPolicy,
)
from nvert.services.pdf.plan_types import TransformPlan
from nvert.services.pdf.publish import (
    PublicationOptions,
    TransformResult,
    _apply_transform,
    _lock_publications,
    _PublicationEntry,
    _publish_bytes,
)
from nvert.services.pdf.types import DocumentInventory, ObjectRef

REPORT_SCHEMA_VERSION: Final[int] = 10
_DEPENDENCIES: Final[tuple[str, ...]] = ("nvert", "nvert-native", "pikepdf", "pyhanko", "pypdf")


class ReportPublicationError(PublicationError):
    """Identify a failure publishing or cleaning up a PDF and report pair."""


def _reference(ref: ObjectRef | None) -> dict[str, int] | None:
    return None if ref is None else {"number": ref.number, "generation": ref.generation}


def _document_id(inventory: DocumentInventory | None) -> list[str] | None:
    if inventory is None or inventory.document_id is None:
        return None
    return list(inventory.document_id)


def _hex(color: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{component:02X}" for component in color)


def _operation(operation: ColorOperation) -> dict[str, object]:
    if isinstance(operation, Invert):
        return {"name": "invert", "canvas": operation.canvas}
    if isinstance(operation, Replace):
        return {
            "name": "replace",
            "from": _hex(operation.source),
            "to": _hex(operation.target),
            "tolerance": operation.tolerance,
        }
    if isinstance(operation, SetColor):
        return {"name": "set", "color": _hex(operation.target)}
    if isinstance(operation, Background):
        return {"name": "background", "color": _hex(operation.color)}
    raise AssertionError("unknown color operation")


def _changed_objects(
    plan: TransformPlan, result: TransformResult | None
) -> list[dict[str, object]]:
    reasons: dict[ObjectRef, set[str]] = {}

    def add(ref: ObjectRef, reason: str) -> None:
        reasons.setdefault(ref, set()).add(reason)

    for content_revision in plan.revisions:
        add(content_revision.stream, "content_color")
    for object_revision in plan.object_revisions:
        add(object_revision.ref, "color_object")
    for clone in plan.isolation.clones:
        add(clone.new, "isolated_stream_clone")
    for copy in plan.isolation.copies:
        add(copy.new, "resource_copy")
    for update in plan.isolation.updates:
        add(update.page, "resource_binding")
    for canvas in plan.canvases:
        add(canvas.page, "canvas_binding")
        add(canvas.stream, "canvas_fill")
    verified = result.verification if result is not None else None
    refs = verified.changed_objects if verified is not None else tuple(reasons)
    return [
        {"object": _reference(ref), "reasons": sorted(reasons.get(ref, {"revision_bookkeeping"}))}
        for ref in sorted(refs, key=lambda item: (item.number, item.generation))
    ]


def transform_report(
    inventory: DocumentInventory,
    plan: TransformPlan,
    result: TransformResult | None,
    output_inventory: DocumentInventory | None = None,
) -> dict[str, object]:
    """Describe one plan or verified publication without document payloads."""
    verification = result.verification if result is not None else None
    publication = result.publication if result is not None else None
    status = (
        "rejected"
        if plan.rejected
        else "planned_partial"
        if result is None and plan.partial
        else "planned"
        if result is None
        else result.status
    )
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": "transform",
        "status": status,
        "input_sha256": inventory.input_sha256,
        "output_sha256": publication.output_sha256 if publication is not None else None,
        "operation": _operation(plan.operation),
        "policy": {
            "images": plan.images,
            "selector": asdict(plan.selector),
            "pages": [page + 1 for page in plan.requested_pages],
            "allow_partial": plan.allow_partial,
            "cmyk_conversion": plan.cmyk_conversion,
        },
        "assumptions": list(plan.assumptions),
        "approximate_colors": plan.approximate,
        # Embedded signatures cover only the revision they signed, never the appended one.
        "signatures": asdict(inventory.signatures) if inventory.signatures is not None else None,
        "effective_versions": {
            "input": inventory.effective_version,
            "output": output_inventory.effective_version if output_inventory is not None else None,
        },
        # An appended revision keeps /ID[0] and may write a new /ID[1].
        "document_id": {
            "input": _document_id(inventory),
            "output": _document_id(output_inventory),
        },
        # An incremental update leaves a linearized input nonoptimized; it is never relinearized.
        "linearization": {
            "input": inventory.linearized,
            "output": output_inventory.linearized if output_inventory is not None else None,
        },
        "dependencies": {
            **{name: version(name) for name in _DEPENDENCIES},
            "libqpdf": plan.qpdf_version,
            "little_cms": plan.lcms_version,
        },
        "profiles": [
            {"object": _reference(profile.stream), "sha256": profile.sha256}
            for profile in plan.profiles
        ],
        "supplied_cmyk_profile_sha256": (
            hashlib.sha256(plan.cmyk_profile).hexdigest() if plan.cmyk_profile is not None else None
        ),
        "pages": {
            "selected": len(plan.requested_pages),
            "changed": len(plan.affected_pages),
            "skipped": len(plan.skipped_pages),
            "skipped_pages": [page + 1 for page in plan.skipped_pages],
        },
        "images": {"policy": plan.images, "excluded_count": plan.counts.images_skipped},
        # A preserved opaque image hides the canvas beneath it; that page keeps the image colors.
        "background": {
            "canvases": plan.counts.canvases,
            "recolored": plan.counts.backgrounds_recolored,
            "opaque_image_pages": [page + 1 for page in plan.opaque_image_pages],
        },
        "changed_objects": _changed_objects(plan, result),
        "preservation": {
            "verified": verification is not None,
            "original_prefix": verification.original_prefix if verification is not None else None,
        },
        "diagnostics": [
            {
                "code": blocker.code.value,
                "page": blocker.page_index + 1 if blocker.page_index is not None else None,
                "object": _reference(blocker.stream),
                "offset": blocker.offset,
                "invocation_path": (
                    [
                        {
                            "kind": frame.kind,
                            "object": _reference(frame.stream),
                            "caller_offset": frame.caller_offset,
                        }
                        for frame in blocker.invocation_path
                    ]
                    if blocker.invocation_path is not None
                    else None
                ),
                "message": blocker.message,
                "disposition": disposition,
            }
            for blocker, disposition in (
                *((item, "rejected") for item in plan.blockers),
                *((item, "skipped") for item in plan.skipped_blockers),
            )
        ],
    }


def inspection_report(inventory: DocumentInventory) -> dict[str, object]:
    """Describe a read-only inventory without credentials or document payloads."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": "inspection",
        "input_sha256": inventory.input_sha256,
        "inventory": asdict(inventory),
    }


def publication_failure_report(
    inventory: DocumentInventory, plan: TransformPlan, error: PdfError
) -> dict[str, object]:
    """Describe a failed planned edit without exposing rejected candidate bytes."""
    report = transform_report(inventory, plan, None)
    report["status"] = "rejected"
    report["diagnostics"] = [
        {
            "code": error.code.value,
            "page": None,
            "object": None,
            "offset": None,
            "invocation_path": None,
            "message": (
                f"PDF published at {error.published_path}; durability is unconfirmed"
                if isinstance(error, PublicationError) and error.published_path is not None
                else "PDF transformation failed before verified publication"
            ),
            "disposition": "rejected",
            "verification_check": error.check if isinstance(error, VerificationError) else None,
        }
    ]
    return report


def failure_report(
    error: PdfError,
    *,
    operation: ColorOperation | None = None,
    policy: TransformPolicy | None = None,
) -> dict[str, object]:
    """Describe a failure before inventory or planning without document payloads."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": "inspection" if operation is None else "transform",
        "status": "rejected",
        "input_sha256": None,
        "output_sha256": None,
        "operation": _operation(operation) if operation is not None else None,
        "policy": (
            {
                "images": policy.images,
                "selector": asdict(policy.selector),
                "pages": [page + 1 for page in policy.pages] if policy.pages is not None else None,
                "allow_partial": policy.allow_partial,
                "cmyk_conversion": policy.cmyk_conversion,
            }
            if policy is not None
            else None
        ),
        "assumptions": [],
        "approximate_colors": False,
        "effective_versions": {"input": None, "output": None},
        "dependencies": {
            **{name: version(name) for name in _DEPENDENCIES},
            "libqpdf": None,
            "little_cms": None,
        },
        "profiles": [],
        "supplied_cmyk_profile_sha256": (
            hashlib.sha256(policy.cmyk_profile).hexdigest()
            if policy is not None and policy.cmyk_profile is not None
            else None
        ),
        "pages": {"selected": None, "changed": 0, "skipped": 0, "skipped_pages": []},
        "images": {"policy": policy.images if policy is not None else None, "excluded_count": 0},
        "changed_objects": [],
        "preservation": {"verified": False, "original_prefix": None},
        "diagnostics": [
            {
                "code": error.code.value,
                "page": None,
                "object": None,
                "offset": None,
                "invocation_path": None,
                "message": "PDF inspection failed before a plan was available",
                "disposition": "rejected",
            }
        ],
    }


def check_report_destination(
    destination: Path, source: Path, output: Path | None, *, overwrite: bool
) -> None:
    """Reject a report path that would overwrite an input, output, or existing file."""
    protected = (source,) if output is None else (source, output)
    if any(destination.resolve() == path.resolve() for path in protected):
        raise PublicationError(RejectionCode.OUTPUT_COLLISION, "report resolves to input or output")
    if destination.exists() and any(
        path.exists() and os.path.samefile(destination, path) for path in protected
    ):
        raise PublicationError(
            RejectionCode.OUTPUT_COLLISION, "report is linked to input or output"
        )
    if not overwrite and os.path.lexists(destination):
        raise PublicationError(RejectionCode.OUTPUT_EXISTS, "report already exists")


def write_report(
    destination: Path,
    payload: dict[str, Any],
    source: Path,
    output: Path | None = None,
    *,
    overwrite: bool = False,
) -> None:
    """Atomically publish one JSON report on the destination filesystem."""
    _write_report(_PublicationEntry(destination), payload, source, output, overwrite=overwrite)


def _write_report(
    entry: _PublicationEntry,
    payload: dict[str, Any],
    source: Path,
    output: Path | None,
    *,
    overwrite: bool,
) -> None:
    destination = entry.path
    check_report_destination(destination, source, output, overwrite=overwrite)
    encoded = (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode()

    try:
        parent = destination.parent.stat()

        def before_publish() -> None:
            check_report_destination(destination, source, output, overwrite=overwrite)

        _publish_bytes(entry, encoded, overwrite, parent, before_publish)
    except OSError as error:
        raise PublicationError(
            RejectionCode.OUTPUT_IO, f"cannot publish report: {error}"
        ) from error


def publish_reported_transform(  # noqa: PLR0913 - needs both destination paths and plan context
    source: Path,
    destination: Path,
    report_path: Path,
    inventory: DocumentInventory,  # noqa: ARG001 - retained for compatibility with callers
    plan: TransformPlan,
    *,
    options: PublicationOptions | None = None,
) -> TransformResult:
    """Publish a verified PDF and report with identity-checked rollback."""
    if plan.rejected:
        return TransformResult("rejected", plan, None)
    selected = options or PublicationOptions()
    check_report_destination(report_path, source, destination, overwrite=selected.overwrite)
    pdf_entry = _PublicationEntry(destination, track_rollback=True)
    report_entry = _PublicationEntry(report_path, track_rollback=True)
    with ExitStack() as cleanup:
        try:
            _lock_publications(cleanup, pdf_entry, report_entry)
        except PublicationError as error:
            raise ReportPublicationError(error.code, str(error)) from error
        cleanup.callback(pdf_entry.close)
        cleanup.callback(report_entry.close)
        try:
            result, source_inventory, output_inventory = _apply_transform(
                source, plan, pdf_entry, selected
            )
            try:
                _write_report(
                    report_entry,
                    transform_report(source_inventory, plan, result, output_inventory),
                    source,
                    destination,
                    overwrite=selected.overwrite,
                )
            except PublicationError as error:
                raise ReportPublicationError(error.code, str(error)) from error
        # Roll back published entries on failure or cancellation.
        except BaseException as error:
            # A PDF sync failure reports the visible output and its unconfirmed durability.
            if isinstance(error, PublicationError) and error.published_path is not None:
                raise
            failures = [
                failure for entry in (report_entry, pdf_entry) if (failure := entry.rollback())
            ]
            if failures:
                raise ReportPublicationError(
                    RejectionCode.OUTPUT_IO, f"{error}. {'; '.join(failures)}"
                ) from error
            raise
        finally:
            retained = tuple(
                path for entry in (report_entry, pdf_entry) if (path := entry.discard_backup())
            )
        if retained:
            backups = ", ".join(str(path) for path in retained)
            raise ReportPublicationError(
                RejectionCode.OUTPUT_IO,
                f"PDF published at {destination} and report published at {report_path}. "
                f"Backup cleanup failed. Retained backups: {backups}",
                published_paths=(destination, report_path),
                retained_backup_paths=retained,
            )
        return result
