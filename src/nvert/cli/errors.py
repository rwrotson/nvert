import json
from collections.abc import Mapping
from typing import Any, Final, override

import typer
from typer.core import TyperGroup

from nvert.cli.context import AppContext
from nvert.services.pdf.errors import PdfError, PublicationError, RejectionCode, VerificationError
from nvert.utils.output import OutputFormat

_HINTS: Final[Mapping[RejectionCode, str]] = {
    RejectionCode.MISSING_SOURCE_PROFILE: (
        "Pass --cmyk-profile PATH, or --cmyk-conversion formula to accept approximate colors."
    ),
}


def _json_error(error: PdfError, hint: str | None) -> dict[str, object]:
    payload: dict[str, object] = {"code": error.code.value, "message": str(error)}
    if isinstance(error, PublicationError):
        if error.published_path is not None:
            payload["published_path"] = str(error.published_path)
            payload["durability_unconfirmed"] = True
        if error.published_paths:
            payload["published_paths"] = [str(path) for path in error.published_paths]
            payload["retained_backup_paths"] = [str(path) for path in error.retained_backup_paths]
    if hint is not None:
        payload["hint"] = hint
    return {"error": payload}


class PdfErrorGroup(TyperGroup):
    """Report PDF service errors with stable command exit codes."""

    @override
    def invoke(self, ctx: Any) -> Any:
        """Convert expected PDF failures to stderr diagnostics."""
        try:
            return super().invoke(ctx)
        except PdfError as error:
            app_context = ctx.find_object(AppContext)
            hint = _HINTS.get(error.code)
            if app_context is not None and app_context.output_format == OutputFormat.json:
                typer.echo(json.dumps(_json_error(error, hint)), err=True)
            else:
                typer.echo(f"Error [{error.code.value}]: {error}", err=True)
                if hint is not None:
                    typer.echo(f"Hint: {hint}", err=True)
            if isinstance(error, VerificationError):
                code = 5
            elif error.code in {
                RejectionCode.INPUT_IO,
                RejectionCode.OUTPUT_IO,
                RejectionCode.OUTPUT_CHANGED,
                RejectionCode.SOURCE_CHANGED,
                RejectionCode.NATIVE_WORKER_FAILED,
            }:
                code = 6
            elif error.code in {RejectionCode.OUTPUT_COLLISION, RejectionCode.OUTPUT_EXISTS}:
                code = 2
            else:
                code = 3
            raise typer.Exit(code) from error
