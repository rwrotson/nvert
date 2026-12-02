# Development, CI, and release

## Environment and dependencies

- Use the uv project environment for tools. Sync from the repository root with `uv sync --all-groups --no-group qa --locked`. Use `uv add` and `uv remove` to update `pyproject.toml` and `uv.lock` together. Use uv to manage `.venv`.
- Put runtime imports in `[project].dependencies` and development and documentation tools in the `dev` and `docs` groups. Declare imported packages directly, including packages already installed transitively. Put transitive security floors in `[tool.uv] constraint-dependencies`.
- Raise a direct dependency's lower bound when using a newer API. The CI `lowest` job tests with `--resolution lowest-direct`.
- The uv build backend packages `nvert` from `src/`. See the [native guide](native.md) for the workspace dependency and [README](../../README.md#development) for development, build, and audit commands.

## Verification and documentation

- Use `uv run poe quick` during development to run Ruff lint, import contracts, and mypy. An already synchronized environment can run these checks offline with a temporary uv cache.

  ```bash
  (
    cache_dir=$(mktemp -d) || exit 1
    trap 'rm -rf -- "$cache_dir"' EXIT
    UV_CACHE_DIR="$cache_dir" UV_OFFLINE=1 UV_NO_SYNC=1 uv run poe quick
  )
  ```

- See the [Poe tasks](../../pyproject.toml) for individual checks. `poe test-fast` skips coverage. `poe test` enforces 95% combined statement and branch coverage with two decimal places. CI also runs lowest-dependency tests, package and docs builds, and security scans.
- Use `poe fmt-check` and `poe lint` for non-rewriting checks. Ruff pre-commit hooks rewrite files. Set up local hooks with `uv run pre-commit install` and run them across all files with `uv run pre-commit run --all-files`. Run `uv run pre-commit run ignored-sources` to check for ignored untracked source and documentation files.
- Keep package behavior and important module details in README or `docs/`. The configuration page is generated from `Settings` by `docs/gen_config_page.py`, and the API reference from source docstrings by `docs/gen_ref_pages.py`. Update these source inputs when changing the generated content.
- Serve docs with `uv run poe docs`. Verify changes with `uv run --group docs properdocs build --strict`.

## CI and release

- [CI](../../.github/workflows/ci.yml) runs on pushes and PRs to `main` and `dev` and is reusable via `workflow_call`. Keep workflow permissions at `contents: read` and pin actions to commit SHAs.
- Native macOS jobs install system libraries through Homebrew. Linux and Windows build pinned libraries using `packages/nvert-native/tools/install_linux_deps.sh` and `install_windows_deps.ps1`. See the workflow for check and qualification jobs.
- [Release](../../.github/workflows/release.yml) runs CI first, then deploys docs to GitHub Pages on `v*` tags or manual dispatch. The Pages source must be **GitHub Actions**. The `github-pages` environment must allow `v*` tags through an explicit rule or unrestricted deployment. The deploy job uses `pages: write`, `id-token: write`, and `contents: read`. Release publishing is limited to GitHub Pages.
- [Dependabot](../../.github/dependabot.yml) opens weekly grouped updates for uv, Actions, and pre-commit. See [versioning and changelog](../../README.md#versioning--changelog) for Commitizen commands.
