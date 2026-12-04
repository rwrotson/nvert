# Reliability review follow-up

Implement the five approved findings in order, with a separate Codex session and one local Conventional Commit per stage. The user authorized automatic continuation and local commit creation. Use the same checkout and verify each commit and Git status before the next stage.

Read the applicable repository guides and check Git status before editing. For each stage run focused regressions, `uv run poe check`, `git diff --check`, and the strict docs build because this plan changes. For stages 2, 3, and 5 also run `uv run --group qa poe qa-check`. Record the outcome, checks, any skips with reasons, and the next stage in this plan before committing.

## Stages

1. **Publication reports.** Build the paired result report from the actual source inventory used by publication. Preserve the service signature and report schema. Return a rejected result before opening locks or writing files for a rejected plan. Test a supplied inventory from another PDF and preservation of both existing files on a rejected overwrite. Commit `fix(pdf): bind publication reports to the verified input`.
2. **Renderer cleanup.** Launch a separate POSIX process group and terminate remaining helpers on timeout, cancellation, or failed worker exit. Reap the direct worker before cleaning its scratch directory. Keep helper temporary directories under that scratch directory. Test timeout and cancellation with a live helper and preserve partial batch handling. Commit `fix(qa): terminate renderer subprocesses on worker failure`.
3. **Corpus recovery.** Keep the SQLite fast path when its validated offset equals JSONL size. On a longer JSONL, scan the authoritative records under the existing lock, keep every complete file through its final `file_end`, remove the unfinished suffix, and rebuild the index. Test failure after JSONL sync but before index update, followed by resume without reprocessing, and incomplete trailing records. Commit `fix(qa): recover completed corpus records from the run log`.
4. **Encrypted input.** Validate explicitly supplied credentials as before. For a qualified encrypted snapshot opened with nonempty credentials, use the existing strict reader and authentication to check the empty password once before partial planning. Plan and publish normally if the empty password opens the snapshot. Test a verified output with a correct owner password and empty user password, and rejection for a required nonempty password or incorrect supplied credentials. Commit `fix(pdf): allow owner credentials for empty-password transforms`.
5. **Corpus checkpoint performance.** Within one fetch reuse successful SHA-256 verification when file identity, size, and timestamps match. Rehash on changed metadata. Retain initial verification of an existing pool and checkpoints after each source. Check digest invocation counts, corruption detection, and the saved pool. Commit `perf(qa): reuse verified corpus objects during fetch`.

## Progress

### Stage 1 implementation session, 2026-12-04

- The paired report uses the source inventory that publication passed to the writer and verifier.
  The service keeps its public signature and report schema. Rejected plans return before destination
  checks, lock creation, or file writes.
- Both regressions reproduced before the fix. The publication and report-file suites passed all
  84 tests after the fix, including the foreign inventory, rejected overwrite, and single
  inspection per distinct snapshot checks.
- `uv run poe check` passed Ruff, import contracts, mypy, and all 2,916 application tests at
  95.04% coverage. All 304 native package tests passed after a separate offline rebuild using
  cached build dependencies. The 84 focused tests passed again against the rebuilt extension.
- After a session restart interrupted `poe check`, `uv run --no-sync poe cpp-check` passed
  formatting, lint, coverage, and sanitizer checks. C++ coverage reached 98.74% lines, 95.15%
  branches, and 100% functions. Three allocator tests skipped because the sanitizer build has no
  accounted allocator.
- `uv run --group docs properdocs build --strict` and `git diff --check` passed.

### Stage 2 implementation session, 2026-12-04

- Renderer workers start in a dedicated POSIX session. Timeout, cancellation, and failed exit
  terminate the process group. The direct worker is reaped before its scratch directory is removed,
  and helpers inherit that directory for temporary files.
- The live-helper regressions reproduced the leak before the fix. All 43 renderer and oracle tests
  passed after the fix, including partial batch recovery. `uv run --group qa poe qa-check` passed
  mypy and all 308 QA tests using the existing environment with sync disabled.
- Four application tests timed out while checks ran concurrently. With six pytest workers and no
  concurrent QA run, the offline `uv run --no-sync poe check` passed the Python checks and all
  2,916 application tests at 95.04% coverage. It rebuilt the native extension with cached build
  dependencies, and all 304 native tests passed. Six focused renderer regressions passed again
  against the rebuilt extension.
- C++ formatting, lint, coverage, and sanitizer checks passed in the same run. Coverage reached
  98.74% lines, 95.15% branches, and 100% functions. The sanitizer build skipped three allocator
  tests because it has no accounted allocator.
- `uv run --group docs properdocs build --strict` passed using the existing environment with sync
  disabled. `git diff --check` passed.

### Stage 3 implementation session, 2026-12-04

- The SQLite fast path checks that the saved offset matches the JSONL size. The locked recovery
  scan preserves all records through the last `file_end`, trims unfinished records, and rebuilds
  the index when the log is ahead.
- Both new regressions reproduced reprocessing after a SQLite write failure that followed JSONL
  sync. All 32 corpus runner tests passed after the fix. Resume preserved the synced completion
  with and without trailing records, and a subsequent resume used the rebuilt index.
- Offline `uv run --no-sync poe check` passed Ruff, import contracts, mypy, and all 2,916
  application tests at 95.05% coverage. The native extension rebuilt using cached build
  dependencies, and all 304 native package tests passed.
- C++ formatting, lint, coverage, and sanitizer checks passed. Coverage reached 98.74% lines,
  95.15% branches, and 100% functions. The sanitizer build skipped three allocator tests because
  it has no accounted allocator.
- `uv run --no-sync --group qa poe qa-check` passed mypy and all 310 QA tests against the rebuilt
  extension. `uv run --no-sync --group docs properdocs build --strict` and `git diff --check`
  passed.

### Stage 4 implementation session, 2026-12-04

- Session `01a24142-dd78-7d51-9aad-c858240d6531`. Planning validates supplied credentials during
  normal inspection. For qualified encrypted inputs with a supplied nonempty password, a strict
  reader checks empty-password access once before strict or partial planning. Publication uses the
  supplied credentials when requested.
- The AESV2 and AESV3 owner-password regressions reproduced the rejection before the fix. All
  86 encryption, planner, and CLI credential tests passed after the fix. The new cases cover
  verified encrypted output, required nonempty passwords, and incorrect supplied credentials. All
  five new cases passed again after rebuilding the native extension.
- Offline `uv run --no-sync poe check` passed Ruff, import contracts, mypy, and all 2,921
  application tests at 95.04% coverage. The native extension rebuilt using cached build
  dependencies, and all 304 native package tests passed.
- C++ formatting, lint, coverage, and sanitizer checks passed. Coverage reached 98.74% lines,
  95.15% branches, and 100% functions. The sanitizer build skipped three allocator tests because
  it has no accounted allocator.
- `uv run --no-sync --group docs properdocs build --strict` and `git diff --check` passed.

### Stage 5 implementation session, 2026-12-04

- Session `01a2414c-2b8c-7e20-99cd-02855881fb11`. Each fetch starts by verifying the existing pool.
  Imports and checkpoints reuse successful SHA-256 verification while device, inode, size,
  modification time, and change time match. Each completed source still saves a checkpoint.
- The digest-count regression reproduced repeated hashing before the fix. All 16 focused corpus
  tests passed after the fix. The new cases check one stored-file digest per unchanged PDF across
  checkpoints, the saved pool and report, and detection of a same-size rewrite or replacement.
- Offline `uv run --no-sync poe check` passed Ruff, import contracts, mypy, and all 2,921
  application tests at 95.04% coverage. The native extension rebuilt using cached build
  dependencies, and all 304 native package tests passed.
- C++ formatting, lint, coverage, and sanitizer checks passed. Coverage reached 98.74% lines,
  95.15% branches, and 100% functions. The sanitizer build skipped three allocator tests because
  it has no accounted allocator.
- Offline `uv run --no-sync --group qa poe qa-check` passed mypy and all 313 QA tests against the
  rebuilt extension. `uv run --no-sync --group docs properdocs build --strict` and
  `git diff --check` passed.

Stage 5 implementation and verification are complete.
