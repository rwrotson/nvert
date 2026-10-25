from typing import Annotated

from typer import Context, Option, Typer

from nvert.cli.callbacks import meta as meta_callbacks
from nvert.cli.commands import v2
from nvert.cli.context import init_app_context
from nvert.cli.errors import PdfV2ErrorGroup
from nvert.utils.output import OutputFormat

app = Typer(cls=PdfV2ErrorGroup, no_args_is_help=True)


@app.callback()
def global_options(
    ctx: Context,
    *,
    verbose: Annotated[bool, Option("--verbose", "-V", help="Enable verbose logging.")] = False,
    output_format: Annotated[
        OutputFormat, Option("--output-format", "-f", help="Output format.")
    ] = OutputFormat.text,
    version: Annotated[  # noqa: ARG001 - eager callback exits
        bool,
        Option("--version", "-v", callback=meta_callbacks.version_cb, is_eager=True),
    ] = False,
    authors: Annotated[  # noqa: ARG001 - eager callback exits
        bool,
        Option("--authors", "-A", callback=meta_callbacks.authors_cb, is_eager=True),
    ] = False,
) -> None:
    """Work with PDF colors through the V2 engine."""
    init_app_context(ctx, output_format, verbose=verbose)


app.command("inspect")(v2.inspect)
app.command("background")(v2.background)
app.command("invert")(v2.invert)
app.command("replace")(v2.replace)
app.command("set")(v2.set_color)
