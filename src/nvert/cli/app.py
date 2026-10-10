from typer import Typer

from nvert.cli.commands import invert
from nvert.cli.errors import ServiceErrorCommand

app = Typer()
# A single command without a callback becomes the root command: `nvert input.pdf`.
app.command(cls=ServiceErrorCommand)(invert)
