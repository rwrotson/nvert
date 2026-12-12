# Getting Started

## Requirements

- Python 3.14+
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- A C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.3, and Little CMS 2.20

## Installation

```bash
git clone <repo-url>
cd nvert
```

Follow the [native dependency setup](https://github.com/rwrotson/nvert#requirements) for macOS
before syncing the Python environment.

```bash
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
uv run nvert invert input.pdf -o selected.pdf --pages 1,3-5
uv run nvert invert input.pdf -o partial.pdf --allow-partial --report partial.json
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

Images use `--images skip|recolor`; recoloring is verified and unsupported requested edits are rejected.
The current CLI also supports `--dry-run`, `--report`, `--overwrite`, `--cmyk-profile`, and
`--cmyk-conversion formula` on relevant color commands. The formula converts DeviceCMYK without a
source profile approximately and marks the result as approximate. Reports are versioned JSON.
Replacing an existing report requires `--overwrite`.

`--pages` takes a comma-separated list of one-based page numbers and inclusive ranges.
The example selects pages 1, 3, 4, and 5 and keeps every other page in the output unchanged.
`--allow-partial` requires `--report`. If page-local blockers prevent edits on selected pages,
nvert leaves those pages unchanged, publishes the verified PDF, and records the skipped pages
and reasons in the report. The command exits with code 4 when it publishes a partial result.

`--password-file` reads a UTF-8 password, removing one trailing newline;
`--password-prompt` reads from an interactive terminal. These options are mutually exclusive.
Passwords are never accepted as command-line values. Qualified encrypted PDFs can be inspected,
but nvert currently rejects transformation when the input needs a nonempty password. Signed PDFs are
transformed, and their signatures no longer cover the output.

## Development Commands

Tasks are available via [poethepoet](https://poethepoet.natn.io/) — run with `uv run poe <name>`:

```bash
uv run poe check        # Python and C++ checks, root and native tests, coverage, sanitizers
uv run poe fmt          # ruff format .
uv run poe fmt-check    # ruff format --check .
uv run poe lint         # ruff check .
uv run poe lint-imports # import-linter layer contracts
uv run poe typecheck    # mypy (strict: src, tests, docs, native package)
uv run poe cpp-check    # native format, lint, coverage, sanitizer checks
uv run poe test         # pytest (parallel, with coverage)
uv run poe native-test  # rebuild nvert-native and run its binding and worker tests
uv run poe test-fast    # pytest without coverage, parallel, random order
uv run poe docs         # properdocs serve
uv run poe audit        # pip-audit over locked dependencies
uv run --group qa poe qa-check  # local QA harness checks, not run in CI
```

Tests run in parallel and in random order. `poe test` enforces 95% combined statement and branch
coverage with two decimal places. pytest-randomly prints the seed at the top of the run. Reproduce
an order-dependent failure with `uv run pytest -p randomly --randomly-seed=<seed>`.
`poe test-fast` skips coverage.

After fetching and selecting a corpus, use `uv run --group qa poe corpus-run --tier smoke --checks structure,render`
for the local QA corpus run. `qa-check` runs separately.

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
