import logging
from dataclasses import dataclass

import typer
from rich.console import Console

from nvert.config import Settings, load_settings
from nvert.utils.console import get_console
from nvert.utils.output import OutputFormat


@dataclass(frozen=True, slots=True)
class AppContext:
    """Hold the settings, console, and output format of one CLI invocation."""

    settings: Settings
    console: Console
    output_format: OutputFormat


def init_app_context(
    ctx: typer.Context, output_format: OutputFormat, *, verbose: bool
) -> AppContext:
    """Store a new invocation context in *ctx* and apply the verbose log level."""
    app_context = AppContext(
        settings=load_settings(), console=get_console(), output_format=output_format
    )
    ctx.obj = app_context
    if verbose:
        root = logging.getLogger()
        root.setLevel(logging.DEBUG)
        for handler in root.handlers:
            handler.setLevel(logging.DEBUG)
    return app_context
