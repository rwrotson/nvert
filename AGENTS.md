# nvert

nvert inspects PDFs and edits their colors in verified incremental revisions without rasterizing content.

- Check Git status before editing. Preserve existing changes and keep secrets and local `.env` files untracked.
- Write documentation, docstrings, and comments in English. Keep them short and factual.

## Where to find instructions

Before editing, read every guide that applies to the change.

- Python application and application tests → [Python](agents/docs/python.md).
- PDF services and their tests → [PDF engine](agents/docs/pdf.md) alongside the Python guide.
- Native package, its tests, or the Python/native boundary → [Native engine](agents/docs/native.md).
- Renderers, corpus, qualification, or `tests/qa/` → [Local QA](agents/docs/qa.md).
- Dependencies, packaging, documentation, CI, or release → [Development](agents/docs/development.md).
- Work governed by an implementation plan → [Plans](agents/plans/README.md).

## Verification

- Run `uv run poe check` after code changes. Run `uv run --group docs properdocs build --strict` after changes to documentation, `properdocs.yml`, or public docstrings.
- Verify with non-rewriting checks. Run formatters or fixes only when intentionally editing files. Report the checks that ran and explain any skips.
- Keep coverage thresholds and lint, type, and import checks in force. Explain necessary suppressions at the affected line.

## Plans and commits

- Save an agreed plan before starting work with multiple independently verifiable stages. Update the applicable plan after each verified stage. Follow the [planning workflow](agents/plans/README.md).
- After each meaningful, verified part, send a one-line English Conventional Commit message and wait for the user to continue. Leave commit creation and amendments to the user.
