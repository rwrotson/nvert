# Transfer functions, XFA, and QA review

Implement all five approved findings in order, using a separate subagent for each stage. The user authorized automatic continuation and local commit creation. Use the same checkout and verify each commit and Git status before the next stage.

Run focused regressions, `uv run poe check`, `git diff --check`, and `uv run --group docs properdocs build --strict` for each stage. Also run `uv run --group qa poe qa-check` for stage 5. Record the results, any skips with reasons, and the next stage before committing.

## Stages

1. Track active transfer functions in the native interpreter and independent verifier, including /TR2 precedence and graphics state scoping. Reject affected color edits with a page-local UNSUPPORTED_COLOR_CHANGE. Test inversion, explicit background, identity and restored state, and partial mode. Commit `fix(pdf): reject color edits under unsupported transfer functions`.
2. Reject planned global XFA removal when the final selection is a proper subset of the document. Enforce the rule independently during verification. Test direct and indirect AcroForm, explicit selection, partial replanning, and full-document transformation. Commit `fix(pdf): protect XFA during selected-page transforms`.
3. Reject planned background changes on static XFA during planning. Keep byte-identical no-ops and make dry-run and publication agree. Test explicit background and added canvas. Commit `fix(pdf): reject unsupported XFA background edits during planning`.
4. Bound individual snapshot and worker-result reads to 1 MiB. Share application snapshot reading while retaining total limits, file identity, and diagnostics. Test growth and exact limits, and repeat the allocation measurement. Commit `perf(pdf): bound read allocations for snapshots and worker results`.
5. Replay selected QA renderers and inversion policies in the minimizer. Support all engines, an explicit T3 pair, image mode, and CMYK conversion, preserving existing defaults. Record replay settings and update qualification docs. Commit `fix(qa): replay corpus settings when minimizing failures`.

## Progress

### Stage 1. Transfer functions

- Both original transfer-function regressions failed before the fix. All 11 focused tests passed
  after rebuilding the native extension. The native interpreter and the verifier independently
  track transfer state for selected paints, shadings, and recolored images.
- Ruff, import contracts, mypy, and all 2,932 application tests passed at 95.05% coverage.
  The native package rebuilt with cached build dependencies and all 304 native tests passed.
- The first C++ coverage run reached 94.97% branches. A regression for inherited Type 3 glyph
  paints raised branch coverage to 95.17%, with 98.75% lines and 100% functions.
- Format and sanitizer checks passed. The sanitizer build skipped three allocator tests because
  it has no accounted allocator. Those tests passed in the coverage build.
- The strict documentation build passed. The next stage is XFA selection.

### Stage 2. XFA selection

- Stage 1 was committed as `954b65e`.
- The five regressions reproduced before the fix. The planner and verifier now require all pages
  for a transform that removes XFA. All 106 focused tests passed.
- The CLI returned exit 3 and `UNSAFE_RESOURCE_ISOLATION` for `--pages 1` on a two-page
  XFA fixture. The command wrote a rejection report and left the PDF destination unused.
- The full check passed with 2,938 application tests at 95.06% coverage and 304 native package
  tests. C++ lint, coverage, and sanitizer checks passed with the same allocator skips as stage 1.
  The strict documentation build and `git diff --check` passed. The next stage is XFA background.

### Stage 3. XFA background

- Stage 2 was committed as `c3a2e44`.
- Four regressions reproduced before the fix. Changed backgrounds on static XFA now receive a
  planning blocker, and byte-identical background requests still pass. All 19 focused tests
  passed, including explicit background, added canvas, and CLI parity.
- The full check passed with 2,943 application tests at 95.06% coverage and 304 native package
  tests. C++ lint, coverage, and sanitizer checks passed with the same allocator skips as stage 1.
  The strict documentation build and `git diff --check` passed. The next stage is bounded reads.

### Stage 4. Bounded reads

- Stage 3 was committed as `372b3af`.
- Three regressions reproduced oversized individual reads before the fix. Snapshot and worker
  response reads now request at most 1 MiB per block. All 371 focused tests passed.
- On a two-byte fixture, peak allocations measured by `tracemalloc` fell from 256.13 to
  1.13 MiB for inspection, from 256.00 to 1.00 MiB for publication, and from 64.13 to
  1.13 MiB for a worker response.
- The full check passed with 2,945 application tests at 95.06% coverage and 306 native package
  tests. C++ lint, coverage, and sanitizer checks passed with the same allocator skips as stage 1.
  The strict documentation build and `git diff --check` passed. The next stage is QA replay.

### Stage 5. QA replay

- Stage 4 was committed as `8b05a54`.
- Both CLI regressions reproduced before the fix. The minimizer accepts every supported renderer,
  an ordered T3 pair, and the two inversion policies. Reports record the renderer or pair and
  both policy values. All 13 focused tests and strict QA type checks passed.
- The full check passed with 2,945 application tests at 95.06% coverage and 306 native package
  tests. C++ lint, coverage, and sanitizer checks passed with the same allocator skips as stage 1.
- The full QA check passed with all 319 tests. The strict documentation build and
  `git diff --check` passed. Implementation and verification are complete.
