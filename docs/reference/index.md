# API Reference

The pages below are generated from public objects in `src/nvert/`.

| Module | Purpose |
|--------|---------|
| `nvert.main` | Initialize logging and run the CLI |
| `nvert.cli.app` | Register the root command |
| `nvert.cli.callbacks.meta` | Handle eager metadata options |
| `nvert.cli.commands.invert` | Parse options and render the inversion result |
| `nvert.cli.context` | Create the invocation context |
| `nvert.cli.errors` | Report service errors and set exit codes |
| `nvert.services.errors` | Define expected use-case failures |
| `nvert.services.invert` | Run an inversion and choose the output path |
| `nvert.services.registry` | Map file extensions to document processors |
| `nvert.services.base` | Define the document processor protocol |
| `nvert.services.modes` | Define image inversion modes |
| `nvert.services.color` | Invert gray, RGB, and CMYK values |
| `nvert.services.pdf.processor` | Walk PDF pages and XObjects |
| `nvert.services.pdf.content` | Invert content stream color operators |
| `nvert.services.pdf.images` | Invert image XObjects |
| `nvert.config.settings` | Define and load application settings |
| `nvert.utils.console` | Configure and share the Rich console |
| `nvert.utils.log` | Configure console and file logging |
| `nvert.utils.meta` | Read installed distribution metadata |
| `nvert.utils.output` | Render text or JSON command output |
| `nvert.utils.stdin` | Read piped stdin |
| `nvert.utils.format` | Define the Rich theme |
| `nvert.utils.emoji` | Define console emoji |
| `nvert.utils.progress` | Create Rich progress bars |
| `nvert.utils.misc` | Locate the project root |
