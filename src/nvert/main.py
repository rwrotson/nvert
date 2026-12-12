import sys
from typing import Final
from warnings import catch_warnings, filterwarnings

from pydantic import ValidationError

from nvert.cli.app import app
from nvert.config import load_settings
from nvert.utils.console import get_console
from nvert.utils.log import setup_logging

CONFIG_ERROR_EXIT_CODE: Final[int] = 2


def main() -> None:
    """Initialize logging and the console, then run the CLI."""
    try:
        settings = load_settings()
    except ValidationError as error:
        sys.stderr.write(f"Invalid configuration: {error}\n")
        sys.exit(CONFIG_ERROR_EXIT_CODE)
    setup_logging(settings.log)
    get_console()
    # pyHanko's lazy signing import can write a warning before a JSON diagnostic.
    with catch_warnings():
        filterwarnings(
            "ignore",
            message=r"DSA is deprecated and support will be removed in a future release\.",
            module=r"pyhanko\.sign\.signers\.pdf_cms$",
        )
        app()
