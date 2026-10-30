from typing import Annotated

from typer import Context, Option, Typer

from nvert.cli.callbacks import meta as meta_callbacks
from nvert.cli.commands import pdf
from nvert.cli.context import init_app_context
from nvert.cli.errors import PdfErrorGroup
from nvert.utils.output import OutputFormat

app = Typer(cls=PdfErrorGroup, no_args_is_help=True)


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
    """Inspect and edit PDF colors without rasterizing content."""
    init_app_context(ctx, output_format, verbose=verbose)


app.command("inspect")(pdf.inspect)
app.command("background")(pdf.background)
app.command("invert")(pdf.invert)
app.command("replace")(pdf.replace)
app.command("set")(pdf.set_color)
