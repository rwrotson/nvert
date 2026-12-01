# Local render qualification

- Use the optional `qa` dependency group for work in `qa/nvert_qa/` and `tests/qa/`. Render checks, corpus runs, and QA tests run locally. CI never installs the group, and `poe test` excludes `tests/qa/`. Import-linter keeps the harness and renderers out of the application.
- Use bounded renderer processes in `render.py`. PDFium and MuPDF are the defaults, with MuPDF ICC disabled to match the screen-sRGB policy. Poppler, PDF.js, and PDFKit are opt-in. `oracle.py` implements tiers T0–T3 using `qa/tolerances.toml`. See sections 9.7–9.8 of the [PDF V2 plan](../plans/pdf-v2-plan.md) for the harness and corpus contracts.
- Keep corpus files, locks, runs, reports, and minimized pages local. The corpus directory defaults to `~/.cache/nvert-corpus` and can be set with `--corpus-dir`.

## Commands

Run from the repository root. See the [qualification guide](../../docs/qualification.md#installed-archive-qualification) for renderer setup, the PDFKit helper build, and the manual viewer checklist.

```bash
uv run --group qa poe qa-check
uv run --group qa poe release-matrix --with-poppler --with-pdfjs --with-pdfkit --with-300-dpi
uv run --group qa poe corpus-fetch --tier smoke --seed 0 --local-dir test_files
uv run --group qa poe corpus-select --tier smoke --seed 0
uv run --group qa poe corpus-run --tier smoke --checks structure,render
uv run --group qa poe corpus-report ~/.cache/nvert-corpus/runs/<run>.jsonl
uv run --group qa poe corpus-minimize <sha256> <page> --check noop --tier T0 --engine pdfium --dpi 72
```

- Use `--export-dir qa-reports/viewer-fixtures-YYYY-MM-DD` on `release-matrix` to prepare manual viewer fixtures.
- Cap corpus downloads with `--max-gib N`. For `corpus-run`, use `--jobs N` (defaults to 6), `--images recolor`, `--engines pdfium,mupdf,poppler,pdfjs,pdfkit`, or `--sha-file FILE` for a subset of the lock.
- `corpus-report` writes HTML and JSON summaries. Pass `--previous <run>.jsonl` to compare with a prior run. `corpus-minimize` reduces a failure to one page.
