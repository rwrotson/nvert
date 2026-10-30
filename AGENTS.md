# AGENTS.md

This file describes repository conventions for coding agents.

## Project Overview

A CLI that inverts PDF color schemes without rasterizing content, built on [pikepdf](https://pikepdf.readthedocs.io/) and [Typer](https://typer.tiangolo.com/) with Rich output, structlog-based structured logging, and Pydantic Settings-based configuration.

Distribution name: `nvert` | Python package: `nvert` | Entry point: `nvert`

`nvert [GLOBAL OPTIONS] {inspect|background|invert|replace|set} INPUT [-o OUTPUT]` inspects a PDF or publishes a verified incremental revision through the V2 engine (default output `<stem>_<command-suffix><suffix>`, for example `<stem>_inverted.pdf`).

## Commands

This project uses [uv](https://docs.astral.sh/uv/) for package management.

`nvert` depends on the `nvert-native` workspace package, so every environment needs a C++20
compiler, CMake, Ninja, pkg-config, libqpdf 12.4.2, and Little CMS 2.19
(`brew install qpdf little-cms2 pkgconf cmake ninja` on macOS).

```bash
# Install dependencies
uv sync --all-groups --no-group qa --locked

# Run the CLI
uv run nvert input.pdf

# Tasks via poethepoet (uv run poe <name>)
uv run poe check        # fmt-check, lint, lint-imports, typecheck, test, cpp-check
uv run poe fmt          # ruff format .
uv run poe fmt-check    # ruff format --check .
uv run poe lint         # ruff check .
uv run poe lint-imports # import-linter layer contracts
uv run poe typecheck    # mypy (strict: src, tests, docs, nvert-native)
uv run poe cpp-check    # cpp-fmt-check, cpp-lint, cpp-coverage, cpp-sanitize
uv run poe cpp-fmt      # clang-format -i on C++ sources and tests
uv run poe cpp-lint     # cpplint and clang-tidy, warnings as errors
uv run poe cpp-test     # GoogleTest suite built with -Werror
uv run poe cpp-coverage # source-based coverage: lines 98%, branches 95%, functions 100%
uv run poe cpp-sanitize # GoogleTest suite and a short scanner fuzz run under ASan and UBSan
uv run poe cpp-fuzz     # local scanner fuzzing; libFuzzer if available (--seconds, --iterations, --seed)
uv run poe test         # pytest (parallel, 95% branch coverage enforced)
uv run poe test-fast    # pytest without coverage, parallel, random order
uv run poe docs         # properdocs serve
uv run poe audit        # pip-audit over locked dependencies
uv run --group qa poe qa-check # local renderer checks; never in CI
uv run --group qa poe release-matrix --with-poppler --with-pdfjs --with-pdfkit --with-300-dpi # build qa/pdfkit/render.swift first; --export-dir qa-reports/viewer-fixtures-YYYY-MM-DD
uv run --group qa poe corpus-fetch --tier smoke --seed 0 --local-dir test_files # add --max-gib N to cap
uv run --group qa poe corpus-select --tier smoke --seed 0
uv run --group qa poe corpus-run --tier smoke --checks structure,render # --jobs N (default 6), --images recolor, --engines pdfium,mupdf,poppler,pdfjs, --sha-file FILE (subset of the lock)
uv run --group qa poe corpus-report ~/.cache/nvert-corpus/runs/<run>.jsonl [--previous <run>.jsonl]
uv run --group qa poe corpus-minimize <sha256> <page> --check noop --tier T0 --engine pdfium --dpi 72

# Or run tools directly
uv run ruff check .
uv run ruff format .
uv run mypy
uv run pytest
uv run pytest --cov

# Install pre-commit, commit-msg, and pre-push hooks
uv run pre-commit install

# Run pre-commit on all files
uv run pre-commit run --all-files

# Versioning
uv run cz bump           # bump version, update CHANGELOG, tag
uv run cz changelog      # update CHANGELOG only

# Serve docs locally (live reload)
uv run poe docs

# Build static docs site as CI does (CI deploys it to GitHub Pages via actions/deploy-pages)
uv run --group docs properdocs build --strict

# Native workspace package
uv build --package nvert-native
uv run --locked --package nvert-native --reinstall-package nvert-native pytest -q -n 0 packages/nvert-native/tests
uv run --locked --package nvert-native python packages/nvert-native/tools/qualification.py
```

## Dependencies

- Put runtime imports in `[project].dependencies`, development tools in the `dev` group, and documentation tools in the `docs` group.
- Change dependencies through uv (`uv add`, `uv remove`) so `pyproject.toml` and `uv.lock` change together. Verify the regular environment with `uv sync --locked --all-groups --no-group qa`.
- Raise a direct dependency's lower bound when code needs a newer API. The locked environment does not check lower bounds; the CI `lowest` job does.
- Do not import packages that are installed only as transitive dependencies (for example `click`, which Typer vendors).
- Security floors for transitive dependencies go in `[tool.uv] constraint-dependencies`.
- Use the project environment for tools. Do not install packages manually into `.venv`.

## Change Workflow

- Inspect `git status` before editing. Preserve existing uncommitted changes and limit edits to the requested task.
- Run `uv run poe check` after code changes. After documentation, `properdocs.yml`, or public docstring changes, also run `uv run --group docs properdocs build --strict`.
- Do not lower coverage thresholds, disable checks, relax import-linter contracts, or add lint and type suppressions solely to pass CI. Explain necessary suppressions at the affected line.
- Use non-rewriting checks (`poe fmt-check`, `poe lint`) for verification; run formatters or `--fix` only when intentionally editing files. Pre-commit's Ruff hooks rewrite files.
- Report which checks ran, which were skipped, and why. `poe test-fast` is not the full CI suite: it skips coverage, and CI also runs the lowest-dependency job, package and docs builds, and security scans.
- When changing public settings, global options, or commands, update `.env.example`, README, and the docs. Do not edit generated pages (configuration, API reference); edit `Settings` field descriptions and source docstrings instead.
- Keep the user's `.env` and secrets untracked.

## CI/CD

`.github/workflows/ci.yml` triggers on push/PR to `main` and `dev` and is reusable via
`workflow_call`. Workflow permissions are `contents: read`; actions are pinned to commit SHAs.
Parallel jobs:

Jobs that build `nvert-native` run on `macos-15` and install its system libraries with Homebrew.

- **`quality`** — `poe fmt-check`, `poe lint`, `poe lint-imports`, `poe typecheck`,
  `poe cpp-fmt-check`, `poe cpp-lint`.
- **`test`** — `poe test` (95% branch coverage).
- **`native`** — native sdist/wheel build, standalone `nvert-native` tests, `poe cpp-coverage`,
  `poe cpp-sanitize`, and a library-hash qualification artifact.
- **`lowest`** — installs the lowest allowed direct dependencies (`--resolution lowest-direct`)
  and runs pytest; it checks the declared lower bounds, which the lock does not.
- **`build`** — Ubuntu, without installing `nvert-native`: `uv build`, `properdocs build --strict`,
  `poe audit`, trivy filesystem scan (CRITICAL/HIGH).

`.github/workflows/release.yml` triggers on version tags (`v*`) and manual `workflow_dispatch`.
It runs CI first, then:

- **`docs`** — builds the site with `properdocs build --strict` and deploys it to **GitHub Pages** via
  `actions/upload-pages-artifact` + `actions/deploy-pages` (the `github-pages` environment).
  Permissions: `pages: write`, `id-token: write`, `contents: read`. There is **no PyPI publish**.

Pages Source must be set to **"GitHub Actions"** (Settings → Pages), and the `github-pages`
environment must allow the `v*` tag (Settings → Environments → Deployment branches and tags → no
restriction, or a `v*` rule) — otherwise the tag-triggered deploy is blocked. Site:
https://rwrotson.github.io/nvert/

Dependabot opens weekly grouped PRs for uv dependencies (`uv.lock`), GitHub Actions, and pre-commit
hooks (`.github/dependabot.yml`).

## Architecture

### Package Layout & Build

Source lives in `src/nvert/` — the standard `src/` layout. The uv build backend is configured in `pyproject.toml`:

```toml
[tool.uv.build-backend]
module-name = "nvert"
module-root = "src"
```

Internal imports use the `nvert.` prefix. Ruff bans relative imports except in package `__init__.py`, which may re-export from sibling modules (`from .module import ...`, never `..`):

```python
from nvert.cli.app import app
from nvert.utils.console import get_console
```

### Entry Point & Startup

`src/nvert/main.py` is minimal: loads `Settings` (invalid configuration exits with code 2), calls `setup_logging(settings.log)`, `get_console()`, then `app()`. The console script entry point is `nvert.main:main`.

### CLI Structure

```
src/nvert/cli/app.py              — Root Typer group; global options callback and the five V2 commands
src/nvert/cli/context.py          — AppContext (settings, console, output format) and init_app_context()
src/nvert/cli/errors.py           — PdfV2ErrorGroup: maps PdfV2Error codes to stderr diagnostics and exit codes
src/nvert/cli/credentials.py      — Bounded password-file and interactive-prompt PDF password sources
src/nvert/cli/callbacks/          — Eager option callbacks that print metadata and exit
src/nvert/cli/commands/v2.py      — `inspect`, `background`, `invert`, `replace`, and `set` commands and options
src/nvert/services/               — Use cases, document processors, and ServiceError subclasses
```

The app is a group whose callback owns the global options (`--verbose`, `--output-format`, `--version`, `--authors`) and stores an `AppContext` in `ctx.obj` with `init_app_context()`. Commands call the V2 service API (`plan_transform`, `apply_transform`, inventory and reports). `PdfV2ErrorGroup` reports `PdfV2Error` in the selected output format and exits with the stable codes documented in the README: 2 for invalid invocations or destinations, 3 for unsupported or malformed input, 4 for verified page-atomic partial output, 5 for verification failures, and 6 for I/O and worker failures. `ServiceErrorCommand` is the generic `ServiceError` reporter; the V2 commands do not use it.

Follow the layers in `docs/architecture.md`: commands call use cases in `nvert.services`; services never import Typer, Rich, structlog, settings, `nvert.cli`, or `nvert.utils`, and only services import pikepdf. Services log with stdlib `logging`. Expected failures raise a `ServiceError` subclass with an `exit_code` instead of `typer.Exit`. import-linter contracts in `pyproject.toml` enforce the boundaries (`uv run poe lint-imports`).

### Native engine

`packages/nvert-native` is a scikit-build-core/nanobind package. `scan.cc` decodes page `Contents`
streams and tokenizes them into exact lexical spans with libqpdf, including the data of qualified
inline images; `interpret.cc` interprets the
graphics state, including Form, annotation appearance, Type 3 glyph, soft-mask, and tiling-pattern invocations, and reports
color instructions, paint uses with their defining color op, and page blockers with stable codes; `color.cc` converts colors between matrix/TRC ICC profiles and
screen sRGB with Little CMS; `core.cc` holds only the Python bindings. Production callers use
`nvert_native.isolated`, which runs scans, interpretations, and color conversions in bounded worker
processes and validates every returned record. The GoogleTest suite and the scanner fuzz target
(`scan_fuzz.cc`, driven by libFuzzer or `fuzz_driver.cc`) live in `packages/nvert-native/tests/cpp/`
and the Python binding and worker tests in `packages/nvert-native/tests/`.

All C++ follows the [Google C++ Style Guide](https://google.github.io/styleguide/cppguide.html):
`.h`/`.cc` files, `#define` guards, the `nvert_native` namespace, Google naming, and include paths
relative to `src/`. `.clang-format`, `.clang-tidy`, and `CPPLINT.cfg` in the package enforce it.
The one deliberate exception is C++ exceptions: libqpdf throws, and failures reach Python as
exceptions whose messages start with a stable rejection code. Do not add `NOLINT` without a
comment that explains why.

### PDF Inversion

All edits happen at the PDF object and operator level; nothing is rasterized. `PdfProcessor` (`services/pdf/processor.py`) walks pages and XObjects, `pdf/content.py` inverts content stream color operators while tracking the `cs`/`CS` color space, `pdf/images.py` inverts image XObjects by `ImageMode`, and `services/color.py` holds the math (CMYK through an RGB round trip). Shared XObjects are deduplicated by `objgen`. A new format implements `DocumentProcessor` (`services/base.py`) and calls `register("ext", Processor)`; see `docs/architecture.md`.

The V2 engine (`services/pdf_v2/`, specified in `docs/pdf-v2-plan.md`) is what every CLI command uses; V1 (`services/pdf/`) is library code only and is never a CLI fallback: `plan_transform` interprets pages through `pdf_v2/native.py` (the only importer of `nvert_native`), resolves every color space independently (`pdf_v2/spaces.py`, `pdf_v2/resolve.py`, `pdf_v2/functions.py`) and converts CIE-based colors through `pdf_v2/profiles.py`, and plans byte patches; with `images="recolor"` it also recolors qualified image and inline image samples (`pdf_v2/images.py`, `pdf_v2/inline_images.py`), and it recolors annotation appearance streams through the same page planner (the native interpreter runs them as `appearance` invocations) and typed annotation colors (`pdf_v2/annotations.py`). `apply_transform` appends, verifies (`verify_transform` with `verify_images`, `verify_inline`, and `verify_annotations`), and publishes one incremental revision. The verifier must not import the planner's image and annotation modules (an import-linter contract); shared syntax lives in `inline_syntax.py`, `appearance_syntax.py`, and `pixels.py`. Never route V2 failures through V1.

pypdf's `DictionaryObject.get` is `dict.get` and returns indirect references unresolved. In `pdf_v2`, read pypdf dictionaries with `resolved_get` or, when the reference itself matters, `unresolved_get` from `pdf_v2/entries.py`; `tests/services/pdf_v2/test_entries.py` rejects `.get("/...")`. Inline image key, color space, filter, and depth names come from one native table (`kInlineKeys` and siblings in `scan.h`, exposed as `_core.inline_header_names` and read by `inline_syntax.py` through `native.inline_header_names`); `test_inline_agreement.py` checks that both parsers accept the same headers.

### Configuration via Environment Variables

`src/nvert/config/settings.py` defines `Settings` (Pydantic `BaseSettings`, prefix `NVERT_`, nested delimiter `__`) with defaults in code and the sections `ConsoleSettings` (`NVERT_CONSOLE__*`) and `LogSettings` (`NVERT_LOG__*`). `load_settings()` reads the environment and `.env`; empty values use defaults. `setup_logging()` and `build_console()` take a section instead of reading the environment themselves.

Every setting needs a `Field(description=...)` and a line in `.env.example`; tests in `tests/config/` enforce both. The docs configuration page is generated from `Settings` by `docs/gen_config_page.py`; do not edit it by hand.

`get_console()` and `get_project_meta()` cache their results.

### Logging (structlog)

`setup_logging()` configures structlog bridged through stdlib via `ProcessorFormatter`. First-party commands use `get_logger()` from `nvert.utils.log` so early logs go to stderr; third-party stdlib loggers share the same handler chain. Console output uses `ConsoleRenderer` by default; set `NVERT_LOG__FORMAT=json` for JSON. File output is always JSON.

Use `structlog.contextvars.bind_contextvars(key=value)` to attach context that appears on every log line.

Before `setup_logging()` is called (e.g. in tests), structlog defaults to stderr output so it never pollutes stdout.

### Documentation Generation

`docs/gen_ref_pages.py` generates API pages from source modules. `docs/gen_config_page.py` builds the configuration page from `Settings` field types, defaults, and descriptions.

### Utilities

| Module | Purpose |
|--------|---------|
| `src/nvert/utils/console.py` | Singleton Rich `Console` with theming |
| `src/nvert/utils/log.py` | structlog setup; file + console handlers configured from `LogSettings` |
| `src/nvert/utils/output.py` | `OutputFormat` enum; `render_output()` and `echo_json()` helpers |
| `src/nvert/utils/stdin.py` | `is_stdin_piped()`, `read_stdin_if_piped()`, `iter_stdin_lines()` |
| `src/nvert/utils/meta.py` | Reads distribution metadata at runtime; scans `direct_url.json` for editable-install compat |
| `src/nvert/utils/format.py` | Rich `Theme` with `info`/`warning`/`danger` styles |
| `src/nvert/utils/emoji.py` | `Emoji` StrEnum for consistent emoji usage |
| `src/nvert/utils/progress.py` | Rich `Progress` bar wired to the project console |
| `src/nvert/utils/misc.py` | `find_project_root()` helper |

### Testing

`tests/` mirrors the package (`cli/`, `config/`, `services/`, `utils/`). Test use cases and processors directly in `tests/services/`, and argument parsing, output, and exit codes with `CliRunner` in `tests/cli/`. Build PDFs in tests with the `make_pdf` and `make_image` fixtures from `tests/conftest.py`; do not commit sample documents (`test_files/` is ignored).

Tests run in parallel (pytest-xdist) and in random order (pytest-randomly); warnings are errors and each test has a 30-second timeout. Autouse fixtures in `tests/conftest.py` remove `NVERT_*` variables, run each test in a temporary working directory (so a local `.env` is not read), restore logging and structlog configuration, and clear the cached console. Tests must not depend on process-wide state or on each other. Reproduce an order-dependent failure with `uv run pytest -p randomly --randomly-seed=<seed>` (the seed is printed at the top of the run).

### Local render qualification

`qa/nvert_qa/` is a local-only harness (Sections 9.7–9.8 of `docs/pdf-v2-plan.md`) using the `qa` dependency group, which CI never installs; import-linter forbids `nvert` from importing it or the renderers. `render.py` renders PDFium/MuPDF pages and opt-in Poppler/PDF.js/PDFKit pages in bounded worker processes (MuPDF with ICC off, matching the screen-sRGB policy), `oracle.py` holds tiers T0–T3 with tolerances from `qa/tolerances.toml`, `corpus/` fetches, selects, and runs the external corpus, `report.py` writes HTML/JSON summaries, and `minimize.py` reduces a failure to one page. Tests live in `tests/qa/` (excluded from `poe test`). Corpus files, locks, runs, reports, and minimized pages stay under `--corpus-dir` (default `~/.cache/nvert-corpus`) and are never committed.

### Type Checking

MyPy runs with `strict = true` and the Pydantic plugin over `src/`, `tests/`, `docs/`, and the
`nvert-native` sources, tests, and tools. Native bindings are typed in `nvert_native/_core.pyi`. All new code must have complete type annotations. Python 3.14 supports union syntax (`X | Y`), which is preferred over `Optional[X]`.

## Commit Handoff

- Do not create or amend commits on the user's behalf.
- After completing and verifying a meaningful, self-contained part of the work, pause before starting the next part.
- At each pause, send the user a one-line English Conventional Commit message for the completed work. Resume when the user asks you to continue.

## Documentation and Comments

- Write documentation, docstrings, and comments in English. Keep them short and factual. Describe each entity's purpose without editorial commentary or tutorials.
- Do not add module docstrings. Package docstrings in `__init__.py` are optional. Put package behavior and important module details in Markdown documentation such as `README.md` or `docs/`.
- Give public classes, functions, and ordinary methods a docstring. Prefer one line describing their overall purpose; do not repeat names, signatures, or type annotations. Ruff checks these in application code. Test functions, fixtures, and standard `dunder` methods are exempt.
- Add docstrings to protected or private objects only when they explain behavior that is not clear from code.
- Keep inline comments only for non-obvious behavior or decisions. Put a short comment on the relevant line when it fits; otherwise place it immediately above. Retain necessary tool directives such as `# noqa` and `# type: ignore`.
- Prefer clearer names and more precise types over comments that restate code.
