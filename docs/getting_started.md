# Getting Started

## Requirements

- Python 3.14+
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- A C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.2, and Little CMS 2.19

On macOS: `brew install qpdf little-cms2 pkgconf cmake ninja`.

## Installation

```bash
git clone <repo-url>
cd nvert
uv sync --all-groups --no-group qa --locked
uv run pre-commit install
```

`pre-commit install` sets up three Git hooks:

- `pre-commit` — file hygiene checks, `uv lock` check, actionlint, ruff (with `--fix`), import-linter, mypy
- `commit-msg` — Conventional Commit format (Commitizen)
- `pre-push` — pytest without coverage

Ruff and mypy run from the locked project environment (`uv run --no-sync`), so hook and CI versions match.

## Running the CLI

```bash
uv run nvert --help
uv run nvert inspect input.pdf
uv run nvert inspect input.pdf --report inventory.json
uv run nvert inspect locked.pdf --password-file ./pdf-password.txt
uv run nvert inspect locked.pdf --password-prompt
uv run nvert invert input.pdf
uv run nvert invert input.pdf -o dark.pdf --images recolor
uv run nvert background input.pdf --color '#202020'
uv run nvert replace input.pdf --from '#FF0000' --to '#E32636'
uv run nvert set input.pdf --target text --color '#474A51'
uv run nvert --verbose --output-format json invert input.pdf
uv run nvert invert input.pdf --dry-run --report plan.json
uv run nvert invert input.pdf --report result.json
```

Shell completion is provided by Typer:

```bash
uv run nvert --install-completion
uv run nvert --show-completion
```

`nvert INPUT` and the V1 `--images decode|pixels` modes are no longer CLI forms. V2 uses
`--images skip|recolor`; recoloring is verified and unsupported requested edits are rejected.
The current CLI also supports `--dry-run`, `--report`, `--overwrite`, `--cmyk-profile`, and
`--cmyk-conversion formula` on relevant color commands. The formula converts DeviceCMYK without a
source profile approximately and marks the result as approximate. Reports are versioned JSON and cannot overwrite an existing file without
`--overwrite`. Page selection and partial output remain in development.

`--password-file` reads a UTF-8 password, removing one trailing newline;
`--password-prompt` reads from an interactive terminal. These options are mutually exclusive.
Passwords are never accepted as command-line values. Qualified encrypted PDFs can be inspected,
but V2 currently rejects transformation when the input needs a nonempty password. Signed PDFs are
transformed, and their signatures no longer cover the output.

## Development Commands

Tasks are available via [poethepoet](https://poethepoet.natn.io/) — run with `uv run poe <name>`:

```bash
uv run poe check        # Python and C++ checks, tests, coverage, sanitizers
uv run poe fmt          # ruff format .
uv run poe fmt-check    # ruff format --check .
uv run poe lint         # ruff check .
uv run poe lint-imports # import-linter layer contracts
uv run poe typecheck    # mypy (strict: src, tests, docs, native package)
uv run poe cpp-check    # native format, lint, coverage, sanitizer checks
uv run poe test         # pytest (parallel, 95% branch coverage enforced)
uv run poe test-fast    # pytest without coverage, parallel, random order
uv run poe docs         # properdocs serve
uv run poe audit        # pip-audit over locked dependencies
uv run --group qa poe qa-check  # local QA harness checks, not run in CI
```

Tests run in parallel and in random order. pytest-randomly prints the seed at the top of the run; reproduce an order-dependent failure with `uv run pytest -p randomly --randomly-seed=<seed>`. `poe test-fast` skips coverage. The local QA corpus run is separate from `qa-check`; use `uv run --group qa poe corpus-run --tier smoke --checks structure,render` after fetching and selecting a corpus.

Or run the tools directly:

```bash
uv run pytest                        # full suite without coverage
uv run pytest --cov                  # with the coverage gate
uv run pytest tests/path/to/test.py  # single file
```

## Versioning & Changelog

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) — enforced by the `commit-msg` pre-commit hook.

```bash
uv run cz bump            # bump version, update CHANGELOG, create tag
uv run cz changelog       # update CHANGELOG without bumping
uv run cz changelog --dry-run
```

Bump type is inferred from commits: `fix:` → patch · `feat:` → minor · `feat!:` / `BREAKING CHANGE:` → major.

## Adding a Document Format

See the [architecture guide](architecture.md#adding-a-document-format).

## Configuration

Behaviour can be overridden via environment variables or a `.env` file. Sections are nested with `__`:

| Prefix | Controls |
|--------|----------|
| `NVERT_CONSOLE__*` | Rich console (width, colors, markup, quiet mode) |
| `NVERT_LOG__*` | Log levels, console renderer, log directory, file rotation |

```env
NVERT_LOG__LEVEL=DEBUG
NVERT_LOG__FORMAT=json
NVERT_CONSOLE__WIDTH=120
```

All variables are listed on the [configuration page](configuration.md).
