import json
from typing import Any

import typer
from typer.core import TyperCommand, TyperGroup

from nvert.cli.context import AppContext
from nvert.services.errors import ServiceError
from nvert.services.pdf_v2.errors import PdfV2Error, RejectionCode, VerificationError
from nvert.utils.output import OutputFormat, error_json

_HINTS = {
    RejectionCode.MISSING_SOURCE_PROFILE: (
        "Pass --cmyk-profile PATH, or --cmyk-conversion formula to accept approximate colors."
    ),
}


class ServiceErrorCommand(TyperCommand):
    """Report service errors on stderr and exit with their exit code."""

    # Typer passes its private vendored Click context, so the parameter is widened to Any.
    def invoke(self, ctx: Any) -> Any:  # noqa: ANN401
        """Run the command and convert service errors into exits."""
        try:
            return super().invoke(ctx)
        except ServiceError as error:
            app_context = ctx.find_object(AppContext)
            if app_context is not None and app_context.output_format == OutputFormat.json:
                error_json(type(error).__name__, str(error))
            else:
                typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(error.exit_code) from error


class PdfV2ErrorGroup(TyperGroup):
    """Report V2 service errors with stable command exit codes."""

    def invoke(self, ctx: Any) -> Any:  # noqa: ANN401 - Typer passes its vendored context
        """Convert expected V2 failures to stderr diagnostics."""
        try:
            return super().invoke(ctx)
        except PdfV2Error as error:
            app_context = ctx.find_object(AppContext)
            hint = _HINTS.get(error.code)
            if app_context is not None and app_context.output_format == OutputFormat.json:
                payload = {"code": error.code.value, "message": str(error)}
                if hint is not None:
                    payload["hint"] = hint
                typer.echo(json.dumps({"error": payload}), err=True)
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
