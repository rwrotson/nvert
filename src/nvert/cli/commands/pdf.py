from contextlib import suppress
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, cast, final

from rich.markup import escape
from typer import Argument, BadParameter, Context, Exit, Option

from nvert.cli.context import AppContext
from nvert.cli.credentials import load_pdf_password
from nvert.services.pdf import (
    Background,
    ColorOperation,
    DocumentInventory,
    InspectionPolicy,
    Invert,
    PaintSelector,
    PdfError,
    RejectionCode,
    Replace,
    SetColor,
    TransformPlan,
    TransformPolicy,
    apply_transform,
    inspect_document,
    plan_transform,
)
from nvert.services.pdf.errors import PublicationError
from nvert.services.pdf.publish import PublicationOptions, PublicationResult, TransformResult
from nvert.services.pdf.report import (
    ReportPublicationError,
    check_report_destination,
    failure_report,
    inspection_report,
    publication_failure_report,
    publish_reported_transform,
    transform_report,
    write_report,
)
from nvert.utils.output import render_output


class Images(StrEnum):
    """Choose how embedded images are handled."""

    skip = "skip"
    recolor = "recolor"


class CmykConversion(StrEnum):
    """Choose how DeviceCMYK colors without a source profile convert."""

    profile = "profile"
    formula = "formula"


class Target(StrEnum):
    """Choose the paint kinds assigned a color by the set command."""

    all = "all"
    text = "text"
    paths = "paths"


class Canvas(StrEnum):
    """Choose whether inversion includes the implicit viewer canvas."""

    invert = "invert"
    preserve = "preserve"


_HEX_COLOR_LENGTH: Final[int] = 7


_SIGNATURE_NOTE: Final[str] = " (signatures no longer cover the output)"


def _opaque_image_note(pages: list[int]) -> str:
    """Name the pages whose preserved opaque images keep their colors over a hidden canvas."""
    if not pages:
        return ""
    listed = ", ".join(str(page) for page in pages)
    return f" (opaque images keep their colors on page(s) {listed})"


def _color(value: str) -> tuple[int, int, int]:
    if len(value) != _HEX_COLOR_LENGTH or not value.startswith("#"):
        raise BadParameter("color must be #RRGGBB")
    try:
        components = bytes.fromhex(value[1:])
        return components[0], components[1], components[2]
    except ValueError as error:
        raise BadParameter("color must be #RRGGBB") from error


def _profile(path: Path | None) -> bytes | None:
    if path is None:
        return None
    try:
        return path.read_bytes()
    except OSError as error:
        raise PdfError(RejectionCode.INPUT_IO, f"cannot read CMYK profile: {path}") from error


def _pages(value: str | None, page_count: int) -> tuple[int, ...] | None:
    if value is None:
        return None
    selected: set[int] = set()
    try:
        for part in value.split(","):
            bounds = part.split("-")
            if len(bounds) not in (1, 2) or any(
                not bound.isascii() or not bound.isdecimal() for bound in bounds
            ):
                raise ValueError
            first, last = int(bounds[0]), int(bounds[-1])
            if first < 1 or last < first:
                raise ValueError
            if last > page_count:
                raise BadParameter(
                    "selected page exceeds document page count", param_hint="--pages"
                )
            selected.update(range(first - 1, last))
    except ValueError as error:
        raise BadParameter("pages must be one-based numbers or inclusive ranges") from error
    return tuple(sorted(selected))


def _selected_pages(
    source: Path, inspection: InspectionPolicy, value: str | None
) -> tuple[int, ...] | None:
    """Validate page ranges against the document before planning."""
    return None if value is None else _pages(value, inspect_document(source, inspection).page_count)


def _default_output(source: Path, suffix: str) -> Path:
    return source.with_name(f"{source.stem}_{suffix}{source.suffix}")


def _require_partial_report(allow_partial: bool, report: Path | None) -> None:
    if allow_partial and report is None:
        raise BadParameter("--allow-partial requires --report", param_hint="--allow-partial")


def _exit_if_partial(result: TransformResult | None) -> None:
    if result is not None and result.status == "partial":
        raise Exit(4)


@final
@dataclass(frozen=True, slots=True)
class _FailureContext:
    report: Path | None
    source: Path
    destination: Path | None
    operation: ColorOperation | None
    policy: TransformPolicy | None
    overwrite: bool


def _record_early_failure(context: _FailureContext, error: PdfError) -> None:
    if context.report is not None and not context.report.exists():
        write_report(
            context.report,
            failure_report(error, operation=context.operation, policy=context.policy),
            context.source,
            context.destination,
        )


def _record_publication_failure(
    context: _FailureContext,
    inventory: DocumentInventory | None,
    plan: TransformPlan,
    error: PdfError,
    *,
    report_existed: bool,
) -> None:
    report = context.report
    destination = context.destination
    if (
        report is None
        or destination is None
        or inventory is None
        or report_existed
        or report.exists()
        or isinstance(error, ReportPublicationError)
    ):
        return
    # Reporting is secondary to the original transformation error.
    with suppress(PublicationError):
        write_report(
            report,
            publication_failure_report(inventory, plan, error),
            context.source,
            destination,
        )


def _publish_or_report(
    context: _FailureContext,
    inventory: DocumentInventory | None,
    plan: TransformPlan,
    inspection: InspectionPolicy,
    *,
    report_existed: bool,
) -> TransformResult:
    destination = context.destination
    if destination is None:
        raise AssertionError("transformation requires an output destination")
    options = PublicationOptions(overwrite=context.overwrite, policy=inspection)
    try:
        if context.report is not None and inventory is not None:
            return publish_reported_transform(
                context.source, destination, context.report, inventory, plan, options=options
            )
        return apply_transform(context.source, plan, destination, options=options)
    except PdfError as error:
        _record_publication_failure(context, inventory, plan, error, report_existed=report_existed)
        raise


def _inventory_for_report(
    context: _FailureContext, policy: TransformPolicy
) -> DocumentInventory | None:
    if context.report is None:
        return None
    try:
        return inspect_document(context.source, policy.inspection)
    except PdfError as error:
        _record_early_failure(context, error)
        raise


def _require_one_cmyk_source(profile: Path | None, conversion: CmykConversion) -> None:
    if profile is not None and conversion == CmykConversion.formula:
        raise BadParameter(
            "--cmyk-profile and --cmyk-conversion formula are mutually exclusive",
            param_hint="--cmyk-conversion",
        )


def _run(  # noqa: PLR0913, PLR0917 - one adapter receives each CLI publication choice
    ctx: Context,
    source: Path,
    operation: ColorOperation,
    suffix: str,
    output: Path | None,
    images: Images,
    cmyk_profile: Path | None,
    *,
    dry_run: bool,
    overwrite: bool,
    report: Path | None = None,
    selector: PaintSelector | None = None,
    password_file: Path | None = None,
    password_prompt: bool = False,
    pages: str | None = None,
    allow_partial: bool = False,
    cmyk_conversion: CmykConversion = CmykConversion.profile,
) -> None:
    app_context = cast(AppContext, ctx.obj)
    _require_one_cmyk_source(cmyk_profile, cmyk_conversion)
    destination = output or _default_output(source, suffix)
    _require_partial_report(allow_partial, report)
    report_existed = report is not None and report.exists()
    if report is not None:
        check_report_destination(report, source, destination, overwrite=overwrite)
    policy = None
    try:
        inspection = InspectionPolicy(
            password=load_pdf_password(password_file, prompt=password_prompt)
        )
        selected_pages = _selected_pages(source, inspection, pages)
        policy = TransformPolicy(
            inspection=inspection,
            selector=selector or PaintSelector(),
            images=images.value,
            pages=selected_pages,
            allow_partial=allow_partial,
            cmyk_profile=_profile(cmyk_profile),
            cmyk_conversion=cmyk_conversion.value,
        )
        plan = plan_transform(source, operation, policy)
    except PdfError as error:
        _record_early_failure(
            _FailureContext(report, source, destination, operation, policy, overwrite), error
        )
        raise
    context = _FailureContext(report, source, destination, operation, policy, overwrite)
    inventory = _inventory_for_report(context, policy)
    if plan.rejected:
        if report is not None and inventory is not None:
            write_report(
                report,
                transform_report(inventory, plan, None),
                source,
                destination,
                overwrite=overwrite,
            )
        first = plan.blockers[0]
        raise PdfError(first.code, first.message)
    result: dict[str, object] = {
        "source": str(source),
        "output": str(destination),
        "status": (
            "planned_partial" if dry_run and plan.partial else "planned" if dry_run else "complete"
        ),
        "changed_pages": len(plan.affected_pages),
        "skipped_pages": len(plan.skipped_pages),
        "images": images.value,
        # Pages whose opaque images are preserved over any canvas, 1-based.
        "opaque_image_pages": [page + 1 for page in plan.opaque_image_pages],
        "approximate": plan.approximate,
        # Embedded signatures cover only their own revision, so they no longer cover the output.
        "signatures_invalidated": inventory is not None and inventory.signed and not dry_run,
    }
    published = None
    if not dry_run:
        published = _publish_or_report(
            context,
            inventory,
            plan,
            policy.inspection,
            report_existed=report_existed,
        )
        result["status"] = published.status
        result["input_sha256"] = plan.input_sha256
        publication = cast(PublicationResult, published.publication)
        result["output_sha256"] = publication.output_sha256
    if report is not None and inventory is not None:
        if dry_run:
            write_report(
                report,
                transform_report(inventory, plan, None),
                source,
                destination,
                overwrite=overwrite,
            )
        result["report"] = str(report)
    render_output(
        result,
        app_context.output_format,
        text_render=lambda: app_context.console.print(
            f"{'Planned' if dry_run else 'Saved'}"
            f"{' partial' if plan.partial else ''}: [bold]{escape(str(destination))}[/bold]"
            f"{' (approximate CMYK colors)' if plan.approximate else ''}"
            f"{_SIGNATURE_NOTE if result['signatures_invalidated'] else ''}"
            f"{_opaque_image_note([page + 1 for page in plan.opaque_image_pages])}"
        ),
    )
    _exit_if_partial(published)


def inspect(  # noqa: PLR0913 - Typer declares each command option as a parameter
    ctx: Context,
    input_path: Annotated[Path, Argument(help="Path to the PDF to inspect.")],
    *,
    report: Annotated[Path | None, Option("--report")] = None,
    overwrite: Annotated[bool, Option("--overwrite")] = False,
    password_file: Annotated[Path | None, Option("--password-file")] = None,
    password_prompt: Annotated[bool, Option("--password-prompt")] = False,
) -> None:
    """Inspect PDF structure without changing the document."""
    app_context = cast(AppContext, ctx.obj)
    if report is not None:
        check_report_destination(report, input_path, None, overwrite=overwrite)
    try:
        inspection = InspectionPolicy(
            password=load_pdf_password(password_file, prompt=password_prompt)
        )
        inventory = inspect_document(input_path, inspection)
    except PdfError as error:
        _record_early_failure(
            _FailureContext(report, input_path, None, None, None, overwrite), error
        )
        raise
    if report is not None:
        write_report(report, inspection_report(inventory), input_path, overwrite=overwrite)
    render_output(asdict(inventory), app_context.output_format)


def invert(  # noqa: PLR0913 - Typer declares each command option as a parameter
    ctx: Context,
    input_path: Annotated[Path, Argument(help="Path to the input PDF.")],
    *,
    output: Annotated[Path | None, Option("--output", "-o")] = None,
    images: Annotated[Images, Option("--images")] = Images.skip,
    canvas: Annotated[Canvas, Option("--canvas")] = Canvas.invert,
    cmyk_profile: Annotated[Path | None, Option("--cmyk-profile")] = None,
    cmyk_conversion: Annotated[CmykConversion, Option("--cmyk-conversion")] = (
        CmykConversion.profile
    ),
    dry_run: Annotated[bool, Option("--dry-run")] = False,
    overwrite: Annotated[bool, Option("--overwrite")] = False,
    report: Annotated[Path | None, Option("--report")] = None,
    password_file: Annotated[Path | None, Option("--password-file")] = None,
    password_prompt: Annotated[bool, Option("--password-prompt")] = False,
    pages: Annotated[str | None, Option("--pages")] = None,
    allow_partial: Annotated[bool, Option("--allow-partial")] = False,
) -> None:
    """Invert selected PDF paint colors."""
    _run(
        ctx,
        input_path,
        Invert(canvas="invert" if canvas == Canvas.invert else "preserve"),
        "inverted",
        output,
        images,
        cmyk_profile,
        dry_run=dry_run,
        overwrite=overwrite,
        report=report,
        password_file=password_file,
        password_prompt=password_prompt,
        pages=pages,
        allow_partial=allow_partial,
        cmyk_conversion=cmyk_conversion,
    )


def background(  # noqa: PLR0913 - Typer declares each command option as a parameter
    ctx: Context,
    input_path: Annotated[Path, Argument(help="Path to the input PDF.")],
    *,
    color: Annotated[str, Option("--color", help="Background color as #RRGGBB.")],
    output: Annotated[Path | None, Option("--output", "-o")] = None,
    dry_run: Annotated[bool, Option("--dry-run")] = False,
    overwrite: Annotated[bool, Option("--overwrite")] = False,
    report: Annotated[Path | None, Option("--report")] = None,
    password_file: Annotated[Path | None, Option("--password-file")] = None,
    password_prompt: Annotated[bool, Option("--password-prompt")] = False,
    pages: Annotated[str | None, Option("--pages")] = None,
    allow_partial: Annotated[bool, Option("--allow-partial")] = False,
) -> None:
    """Set a proven page background or add an authorized canvas fill."""
    _run(
        ctx,
        input_path,
        Background(_color(color)),
        "background",
        output,
        Images.skip,
        None,
        dry_run=dry_run,
        overwrite=overwrite,
        report=report,
        password_file=password_file,
        password_prompt=password_prompt,
        pages=pages,
        allow_partial=allow_partial,
    )


def replace(  # noqa: PLR0913 - Typer declares each command option as a parameter
    ctx: Context,
    input_path: Annotated[Path, Argument(help="Path to the input PDF.")],
    *,
    source_color: Annotated[str, Option("--from", help="Source color as #RRGGBB.")],
    target_color: Annotated[str, Option("--to", help="Target color as #RRGGBB.")],
    output: Annotated[Path | None, Option("--output", "-o")] = None,
    tolerance: Annotated[int, Option("--tolerance", min=0, max=255)] = 0,
    images: Annotated[Images, Option("--images")] = Images.skip,
    cmyk_profile: Annotated[Path | None, Option("--cmyk-profile")] = None,
    cmyk_conversion: Annotated[CmykConversion, Option("--cmyk-conversion")] = (
        CmykConversion.profile
    ),
    dry_run: Annotated[bool, Option("--dry-run")] = False,
    overwrite: Annotated[bool, Option("--overwrite")] = False,
    report: Annotated[Path | None, Option("--report")] = None,
    password_file: Annotated[Path | None, Option("--password-file")] = None,
    password_prompt: Annotated[bool, Option("--password-prompt")] = False,
    pages: Annotated[str | None, Option("--pages")] = None,
    allow_partial: Annotated[bool, Option("--allow-partial")] = False,
) -> None:
    """Replace matching PDF paint colors."""
    _run(
        ctx,
        input_path,
        Replace(_color(source_color), _color(target_color), tolerance),
        "replaced",
        output,
        images,
        cmyk_profile,
        dry_run=dry_run,
        overwrite=overwrite,
        report=report,
        password_file=password_file,
        password_prompt=password_prompt,
        pages=pages,
        allow_partial=allow_partial,
        cmyk_conversion=cmyk_conversion,
    )


def set_color(  # noqa: PLR0913 - Typer declares each command option as a parameter
    ctx: Context,
    input_path: Annotated[Path, Argument(help="Path to the input PDF.")],
    *,
    target: Annotated[Target, Option("--target")] = Target.all,
    color: Annotated[str, Option("--color", help="Target color as #RRGGBB.")],
    output: Annotated[Path | None, Option("--output", "-o")] = None,
    images: Annotated[Images, Option("--images")] = Images.skip,
    cmyk_profile: Annotated[Path | None, Option("--cmyk-profile")] = None,
    cmyk_conversion: Annotated[CmykConversion, Option("--cmyk-conversion")] = (
        CmykConversion.profile
    ),
    dry_run: Annotated[bool, Option("--dry-run")] = False,
    overwrite: Annotated[bool, Option("--overwrite")] = False,
    report: Annotated[Path | None, Option("--report")] = None,
    password_file: Annotated[Path | None, Option("--password-file")] = None,
    password_prompt: Annotated[bool, Option("--password-prompt")] = False,
    pages: Annotated[str | None, Option("--pages")] = None,
    allow_partial: Annotated[bool, Option("--allow-partial")] = False,
) -> None:
    """Assign one color to selected PDF paint kinds."""
    selector = PaintSelector(
        paths=target != Target.text,
        text=target != Target.paths,
        stencils=target != Target.text,
        shadings=target != Target.text,
    )
    _run(
        ctx,
        input_path,
        SetColor(_color(color)),
        "set",
        output,
        images,
        cmyk_profile,
        dry_run=dry_run,
        overwrite=overwrite,
        selector=selector,
        report=report,
        password_file=password_file,
        password_prompt=password_prompt,
        pages=pages,
        allow_partial=allow_partial,
        cmyk_conversion=cmyk_conversion,
    )
