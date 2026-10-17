# nvert

A CLI that inverts PDF color schemes **without rasterizing** content. Edits happen at the PDF object and operator level, so the output stays vector-accurate, searchable, and resolution-independent.

## Requirements

- Python 3.14+
- uv
- C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.2, and Little CMS 2.19

On macOS, install the native build dependencies with
`brew install qpdf little-cms2 pkgconf cmake ninja`.

## Installation

`nvert` is not published to PyPI. Install it from the repository root:

```bash
uv tool install .
```

The command above runs the V1 CLI. The V2 engine is currently a service API and local
qualification harness; its CLI is planned for Stage 7.

## Usage

```bash
nvert input.pdf                     # writes input_inverted.pdf next to the input
nvert input.pdf -o dark.pdf         # explicit output path
nvert input.pdf --images pixels     # invert decoded image samples
nvert input.pdf --images skip       # leave images unchanged
nvert -f json input.pdf             # machine-readable result on stdout
```

| Flag | Short | Default | Effect |
|------|-------|---------|--------|
| `--output` | `-o` | `<name>_inverted.<ext>` | Output path |
| `--images` | `-i` | `decode` | Raster image handling, see below |
| `--output-format` | `-f` | `text` | `text` (Rich) or `json` (stdout) |
| `--verbose` | `-V` | off | Sets log level to DEBUG |
| `--version` | `-v` | — | Print version and dependency list, then exit |
| `--authors` | `-A` | — | Print author contacts, then exit |

`--images` modes:

| Mode | Effect |
|------|--------|
| `skip` | Images are left as-is |
| `decode` | Flips the image `/Decode` array; metadata only, pixel data is untouched |
| `pixels` | Decodes the image stream and inverts every sample; streams that cannot be decoded (e.g. JPEG) fall back to `decode` |

Diagnostics go to stderr. Exit codes: `0` success, `1` missing or unreadable document, `2` usage error or unsupported format. With `-f json`, errors are written to stderr as `{"error": {"type": ..., "message": ...}}`.

Shell completion: `nvert --install-completion` or `nvert --show-completion`.

## How It Works

| Color location | PDF syntax | Strategy |
|---|---|---|
| Vector fill/stroke (device) | `g`, `G`, `rg`, `RG`, `k`, `K` | Replace operands with `1 − x` |
| Vector fill/stroke (generic) | `sc`, `SC`, `scn`, `SCN` | Track the color space set by `cs`/`CS`; invert Gray/RGB/CMYK/Cal*/Lab, leave others |
| CMYK values | `k`, `K` | CMYK → RGB → invert → CMYK; a per-component complement over-saturates blacks |
| Raster images | Image XObjects | `--images` mode |
| Form XObjects | Streams | Patched like page content; nested resources are visited recursively |
| Page background | — | A black rectangle covering the media box is drawn first |

Shared XObjects are inverted once. `docs/architecture.md` describes the code layout.

## Configuration

Settings are read from `NVERT_*` environment variables and `.env`; the process environment wins. Sections are nested with `__`:

| Prefix | Controls |
|--------|----------|
| `NVERT_CONSOLE__*` | Rich console (width, colors, markup, quiet mode) |
| `NVERT_LOG__*` | Log levels, console renderer, log directory, file rotation |

```env
NVERT_LOG__LEVEL=DEBUG
NVERT_LOG__FORMAT=json
```

See `.env.example` and the generated configuration page in the documentation.

## Development

```bash
uv sync --all-groups --no-group qa --locked
uv run pre-commit install

uv run poe check       # Python and C++ quality gates, tests, coverage, sanitizers
uv run poe fmt
uv run poe test-fast
uv run poe docs
uv run poe audit
```

Or run the tools directly:

```bash
uv run pytest
uv run pytest tests/path/to/test.py
```

## Docs

```bash
uv run --group docs properdocs serve
uv run --group docs properdocs build
```

Source is in `docs/`. ProperDocs generates the API reference from public docstrings. The release workflow deploys the site to GitHub Pages.

## Project Structure

```
src/
└── nvert/
    ├── main.py              # entry point
    ├── cli/
    │   ├── app.py           # root Typer app with the single invert command
    │   ├── context.py       # AppContext stored in ctx.obj
    │   ├── errors.py        # ServiceError → stderr message and exit code
    │   ├── callbacks/       # eager option callbacks (--version, --authors)
    │   └── commands/
    │       └── invert.py    # `nvert INPUT` command
    ├── config/              # Settings with console and log sections
    ├── services/            # use cases; no Typer, Rich, or settings
    │   ├── invert.py        # run_invert() use case
    │   ├── registry.py      # extension → DocumentProcessor
    │   ├── color.py         # inversion math, CMYK↔RGB
    │   └── pdf/             # PdfProcessor, content stream and image patching
    └── utils/               # console, logging, output, metadata helpers
```

## Versioning & Changelog

Commits follow [Conventional Commits](https://www.conventionalcommits.org/), enforced by a `commit-msg` hook.

```bash
uv run cz bump
uv run cz changelog --dry-run
```

## CI/CD

`.github/workflows/ci.yml` runs on every push/PR to `main` and `dev`: format and lint checks, import contracts, strict mypy, tests with a 95% branch coverage gate, a lowest-dependency test job, package and docs builds, pip-audit, and trivy. `.github/workflows/release.yml` deploys the docs to GitHub Pages on `v*` tags.

## Author

Igor Lashkov — igorlashkov23@gmail.com
