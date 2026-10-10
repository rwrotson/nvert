from pathlib import Path
from typing import Annotated

from rich.markup import escape
from typer import Argument, Context, Option

from nvert.cli.callbacks import meta as meta_callbacks
from nvert.cli.context import init_app_context
from nvert.services.invert import run_invert
from nvert.services.modes import ImageMode
from nvert.utils.log import get_logger
from nvert.utils.output import OutputFormat, render_output

log = get_logger()


def invert(  # noqa: PLR0913 - Typer declares every CLI option as a parameter
    ctx: Context,
    input_path: Annotated[
        Path,
        Argument(help="Path to the input document.", show_default=False),
    ],
    *,
    output: Annotated[
        Path | None,
        Option(
            "--output",
            "-o",
            help="Output path. Defaults to <name>_inverted.<ext> next to the input.",
            show_default=False,
        ),
    ] = None,
    images: Annotated[
        ImageMode,
        Option(
            "--images",
            "-i",
            help=(
                "Embedded raster images: 'skip' leaves them unchanged, "
                "'decode' flips the PDF /Decode array (metadata only), "
                "'pixels' inverts the decoded sample data."
            ),
        ),
    ] = ImageMode.decode,
    verbose: Annotated[
        bool,
        Option("--verbose", "-V", help="Enable verbose (DEBUG) logging."),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        Option("--output-format", "-f", help="Output format."),
    ] = OutputFormat.text,
    version: Annotated[  # noqa: ARG001
        bool,
        Option(
            "--version",
            "-v",
            help="Show the application's version and exit.",
            callback=meta_callbacks.version_cb,
            is_eager=True,
        ),
    ] = False,
    authors: Annotated[  # noqa: ARG001
        bool,
        Option(
            "--authors",
            "-A",
            help="Show the application's authors contacts and exit.",
            callback=meta_callbacks.authors_cb,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Invert document colors without rasterizing content."""
    app_context = init_app_context(ctx, output_format, verbose=verbose)
    result = run_invert(input_path, output, images)

    log.debug("document inverted", source=str(result.source), output=str(result.output))

    render_output(
        {"source": str(result.source), "output": str(result.output), "images": result.images},
        app_context.output_format,
        text_render=lambda: app_context.console.print(
            f"Saved: [bold]{escape(str(result.output))}[/bold]"
        ),
    )
