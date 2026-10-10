import json

import typer
from rich.console import Console
from typer.testing import CliRunner

from nvert.cli.context import AppContext
from nvert.cli.errors import ServiceErrorCommand
from nvert.config import Settings
from nvert.services.errors import InvalidInputError, ServiceError
from nvert.utils.output import OutputFormat

runner = CliRunner()


def make_app(error: ServiceError, output_format: OutputFormat | None = None) -> typer.Typer:
    app = typer.Typer()

    @app.command(cls=ServiceErrorCommand)
    def command(ctx: typer.Context) -> None:
        if output_format is not None:
            ctx.obj = AppContext(
                settings=Settings(), console=Console(), output_format=output_format
            )
        raise error

    return app


def test_service_error_without_context_is_reported_as_text() -> None:
    result = runner.invoke(make_app(ServiceError("boom")), [])
    assert result.exit_code == 1
    assert result.stderr == "Error: boom\n"


def test_service_error_in_text_mode_uses_its_exit_code() -> None:
    result = runner.invoke(make_app(InvalidInputError("bad input"), OutputFormat.text), [])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "Error: bad input\n"


def test_service_error_in_json_mode_is_reported_as_json() -> None:
    result = runner.invoke(make_app(InvalidInputError("bad input"), OutputFormat.json), [])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert json.loads(result.stderr) == {
        "error": {"type": "InvalidInputError", "message": "bad input"}
    }
