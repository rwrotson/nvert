# Notes

## Build Backend

`uv_build` loads the `nvert` package from `src/`:

```toml
[tool.uv.build-backend]
module-name = "nvert"
module-root = "src"
```

## Package Metadata at Runtime

`nvert.utils.meta` reads the installed distribution's name, version, and dependencies. Editable `uv_build` installs omit `top_level.txt`, so `Meta.load_from_installed_package()` resolves the distribution through `direct_url.json` before using `packages_distributions()`.

## structlog Integration

`nvert.utils.log` connects [structlog](https://www.structlog.org/) to stdlib logging through `ProcessorFormatter`:

- `get_logger()` creates first-party loggers; third-party stdlib loggers use the same handlers.
- Console logs use Rich-style output or JSON when `NVERT_LOG__FORMAT=json`.
- File logs use JSON in the user log directory; `NVERT_LOG__DIR` overrides the directory.
- Timestamps are ISO 8601 in UTC.
- `structlog.contextvars.bind_contextvars()` adds fields to subsequent logs in the current context.

`main()` calls `setup_logging()`. Before setup, structlog writes to stderr to keep JSON command output on stdout valid.

## Output Format Pattern

The command stores an `AppContext` with `init_app_context()` and calls `render_output()`:

```python
app_context = init_app_context(ctx, output_format, verbose=verbose)
render_output(
    {"key": value},
    app_context.output_format,
    text_render=lambda: app_context.console.print(...),
)
```

JSON output goes to stdout; diagnostics go to stderr. In text mode, `render_output()` uses `text_render` when provided and the Rich console otherwise.

## Single-Command App

`cli/app.py` registers one command and no callback, so Typer runs it as the root command and `nvert INPUT` needs no subcommand name. Global options such as `--version` and `--output-format` are options of that command. Adding a second command turns the app into a group, which then needs a callback for shared options and a group class that reports `ServiceError`.

## pikepdf Content Streams

`pikepdf.parse_content_stream()` returns `ContentStreamInstruction` and `ContentStreamInlineImage` objects. `patch_content_stream()` returns new `ContentStreamInstruction` objects for patched operators and the original inline images, and `pikepdf.unparse_content_stream()` serializes them. Numbers are written with five decimal places.

## Documentation Toolchain

The site is built with [ProperDocs](https://properdocs.org/), a maintained continuation of MkDocs 1.x that reads the same configuration (`properdocs.yml`) and runs MkDocs themes and plugins unchanged. MkDocs 2.0 drops the plugin and theme system, and Material for MkDocs requires `mkdocs<2`, so the `mkdocs` package stays on 1.x as a library dependency of the plugins. Running `properdocs` instead of `mkdocs` also avoids the MkDocs 2.0 warnings printed by Material and the plugins.

[Zensical](https://zensical.org/), the successor to Material for MkDocs, does not support `mkdocs-gen-files` yet; the API reference and configuration pages depend on it.

## Commitizen & Versioning

[Commitizen](https://commitizen-tools.github.io/commitizen/) reads Conventional Commit messages to select the next version and update `CHANGELOG.md`. Its settings are in `pyproject.toml`:

```toml
version_provider = "uv"
update_changelog_on_bump = true
major_version_zero = true
```

The `commit-msg` hook checks Conventional Commit format.
