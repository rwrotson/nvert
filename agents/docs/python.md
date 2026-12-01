# Python application

## Layers and CLI

- Use absolute `nvert.` imports. Ruff permits relative sibling re-exports in package `__init__.py` files.
- Keep startup in `nvert.main:main`. Load settings, initialize logging and console, then invoke the Typer app. Invalid configuration exits with code 2.
- Keep global options in the root callback and pass application state through `AppContext` in `ctx.obj`. Command handlers call service use cases and render results. `PdfErrorGroup` maps service errors to stderr diagnostics in the selected output format. Follow the [CLI exit codes](../../README.md#usage).
- Keep services independent of Typer, Rich, structlog, settings, `nvert.cli`, and `nvert.utils`. Only services import pikepdf. Services use stdlib `logging` and raise `PdfError` subclasses with stable `RejectionCode` values for expected failures. See the [layer contracts](../../docs/architecture.md).

## Settings and logging

- Define settings and defaults in `nvert/config/settings.py`. `load_settings()` reads `NVERT_*` and `.env`, using `__` for nested settings and ignoring empty values. Pass settings sections to `setup_logging()` and `build_console()`.
- Read settings and configure global logging during explicit startup. Keep both out of module import time.
- Give each setting a `Field(description=...)` and a line in `.env.example`. Update `.env.example`, README, and relevant docs when public settings, global options, or commands change. Update the source metadata for generated configuration and API pages.
- Use `get_logger()` from `nvert.utils.log` in CLI code. Structlog defaults to stderr before setup. After setup, it shares the stdlib handler chain through `ProcessorFormatter`. Bind log context with `structlog.contextvars.bind_contextvars()`. The console uses `ConsoleRenderer` by default, `NVERT_LOG__FORMAT=json` selects JSON, and log files always use JSON.
- `get_console()` and `get_project_meta()` cache their results.

## Types, formatting, and comments

- Fully annotate new code and use `X | Y` for unions. Mypy runs in strict mode with the Pydantic plugin over application code, tests, docs, and native Python sources, tests, and tools.
- Use explicit `Final[T]` for fixed module and class constants. Prefer read-only interfaces such as `Mapping` for lookup tables where callers only read them. Preserve existing public collection types and runtime types. Keep enum members, model fields, caches, and mutable state outside this convention.
- Mark private concrete classes with `@final` when they have no subclasses or extension role. Keep public classes, protocols, Pydantic models, and extensible base classes open to subclassing.
- Give public classes, functions, and ordinary methods short purpose docstrings. Test functions, fixtures, and standard dunder methods are exempt. Use private docstrings for non-obvious behavior. Reserve module-level docstrings for optional package descriptions in `__init__.py`.
- Keep signatures, calls, and collection literals on one line when they fit. In multiline forms, put one entry per line and use a trailing comma after the last entry when there are two or more entries so Ruff preserves the layout. Keep required commas and commas inserted by Ruff in wrapped single-entry forms.
- Comment on non-obvious behavior or decisions beside the relevant code. An above-line comment applies to the next line or contiguous group. Use blank lines to separate that group from surrounding code unless it starts or ends a block. Keep necessary tool directives and prefer clear names and precise types to restating code.

## Tests

- Mirror the source layout in `tests/`. Test use cases directly in `tests/services/` and CLI arguments, output, and exit codes with `CliRunner`. Build fixtures with `make_pdf` and `make_image` from `tests/conftest.py`. Keep sample documents in ignored `test_files/`.
- Tests run in parallel and random order, with warnings as errors and a 30-second timeout. Autouse fixtures isolate `NVERT_*` and the working directory, restore logging and structlog, and clear the console cache. Keep tests independent of process-wide state and one another.
- Use HTTP fakes for corpus tests that exercise remote access. Reserve live requests for manual corpus runs.
- Reproduce order-dependent failures with `uv run pytest -p randomly --randomly-seed=<seed>` using the seed printed by pytest.
