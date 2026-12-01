# Developer workflow and typing

Adopt selected practices from Mixtable and the Python library template at `/Users/rwrotson/dev/templates/python-lib-template` (commit `64d0fde`). Keep the current formatter, test network configuration, release workflows, and dependency groups.

Use a fresh session for each stage. Read the root agent instructions and applicable guides, check Git status, and implement only the first pending stage. Preserve the existing deletion of `CLAUDE.md` as a separate change. Record the outcome, checks, skips, and next stage here. Give the user a one-line English Conventional Commit message and stop at the stage boundary.

## 1. Local checks and guides

Status: Verified on 2026-12-01.

- Add a Poe `quick` task composed of `lint`, `lint-imports`, and `typecheck`. Document its use during development and how to run it with an isolated temporary uv cache, offline and without syncing, in an already synchronized environment.
- Add an `ignored-sources` pre-commit hook. Report ignored untracked `.py`, `.pyi`, `.cc`, `.h`, and `.md` files in source, test, QA, documentation, agent, and native-package directories. Exclude generated build output, caches, and local artifacts.
- Ignore `.env.*` and keep `.env.example` eligible for tracking.
- In the Python guide, keep settings reads and global logging setup out of import time, require HTTP fakes for corpus tests, and describe Ruff's multiline layout and the scope of above-line comments.
- Run `poe quick`, the strict docs build, and `git diff --check`. Check the ignore rules with `git check-ignore`. Exercise the hook on the project and in a disposable repository with intentionally ignored source and generated files.

Verification on 2026-12-01

- The documented offline `poe quick` command passed using an empty temporary uv cache and the synchronized environment. Ruff passed, all seven import contracts held, and mypy checked 157 files. The strict ProperDocs build and `git diff --check` passed.
- `git check-ignore --no-index` confirmed that `.env` and `.env.*` are ignored and `.env.example` can be tracked at the root and in a subdirectory.
- Pre-commit configuration validation and `ignored-sources` passed in the project. In a disposable repository, the hook reported all seven ignored source fixtures across the six directories, including a filename with spaces. It passed after those fixtures were removed, with ignored generated files still present.
- `uv run poe check` passed the Python static checks and ran 2,834 passing application tests. Coverage reported 94.95% against the 95% threshold. A clean archive of `HEAD` with the same test seed also passed all 2,834 tests and reported 94.94% coverage. The empty offline cache blocked the native rebuild. Running `poe native-test` with the cached build dependencies rebuilt the extension and passed all 301 native tests.
- `poe cpp-check` passed when run separately. Three allocator tests skipped in the sanitizer build because it has no accounted allocator.

Next stage is 2, [Explicit overrides](#2-explicit-overrides).

## 2. Explicit overrides

Status: Verified on 2026-12-01.

- Enable mypy's `explicit-override` error code and add `typing.override` to the methods reported by mypy, including test overrides. The planning run reported 10 methods in five files.
- Run `uv run poe check` without weakening existing checks.

Verification on 2026-12-01

- Mypy passed for 157 files after the ten planned annotations. The QA type check uses the same mypy configuration and passed for 26 files after six additional annotations in the corpus reader. Removed the Ruff suppressions made redundant by `@override`.
- `uv run poe check` exited successfully with an isolated temporary uv cache, offline and without syncing, after the default cache was denied by the sandbox. All 2,834 application tests and 301 native tests passed. Pytest-cov displayed 94.95% against the 95% threshold. The effective whole-percent precision rounds the gate result to 95%. Stage 1 already confirmed the unrounded shortfall on clean `HEAD`.
- C++ format, lint, coverage, sanitizer, and scanner fuzz checks passed in the full run. Three allocator tests skipped in the sanitizer build because it has no accounted allocator.
- All 13 corpus tests, `poe fmt-check`, `poe quick`, the strict ProperDocs build, and `git diff --check` passed. Stopped the optional full QA test run after the focused corpus suite passed.

Next stage is 3, [Constants and leaf classes](#3-constants-and-leaf-classes).

## 3. Constants and leaf classes

Status: Verified on 2026-12-01.

- Annotate actual module and class constants in `src/nvert` and the Python source of `nvert_native` with explicit `Final[T]`. Use read-only collection interfaces where existing usage allows them. Preserve runtime values and types. Exclude enum members, model fields, caches, and mutable state.
- Use `@final` on internal concrete classes with no subclasses or extension role. Preserve subclassing for exported classes, protocols, Pydantic models, and extensible base classes. Document the convention for new code.
- Run `uv run poe check` and review the diff for public type compatibility and preservation of constant values.

Verification on 2026-12-01

- Added explicit `Final[T]` to 330 application constants and 36 native package constants. Private lookup tables use `Mapping` where callers only read them. Retained concrete dictionary annotations for `COMPONENTS`, `DEVICE_CHANNELS`, and `INVERSION_DUALS` to preserve their public types. Marked 52 application classes and seven native package classes as final. Documented both conventions in the Python guide.
- Compared both packages with clean `HEAD`. All 366 constant initializers, values, and runtime types matched, along with package export lists and 173 public-class subclass checks. No tracked Python class declares a newly final class as a base.
- `uv run poe check` exited successfully with an isolated temporary uv cache, offline and without syncing. All 2,834 application tests and 301 native tests passed. Pytest-cov printed 94.98% against the 95% threshold. The configured whole-percent precision rounded the result to 95% for the exit status. C++ format, lint, coverage, sanitizer, and scanner fuzz checks passed. Three allocator tests skipped in the sanitizer build because it has no accounted allocator.
- `poe quick`, `poe qa-typecheck`, the strict ProperDocs build, and `git diff --check` passed. The full QA suite is outside this stage's verification scope.

Stage 3 completes this plan.
