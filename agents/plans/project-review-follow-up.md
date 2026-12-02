# Project review follow-up

Implement all seven approved findings in sequence. Use a fresh Codex session and one English Conventional Commit per stage. The user authorized automatic continuation and commit creation. Use the same checkout and verify each commit before starting the next session. Include this plan and its index entry in the first commit.

Check Git status and read the applicable guides before editing. Run targeted regressions, `uv run poe check` after code changes, and `uv run --group docs properdocs build --strict` after documentation or public docstring changes. Record the session ID, verification, any skips with reasons, and the next stage here before committing. Keep unrelated changes and secrets out of the commits.

## Stages

1. **Linux audit.** Lock pip-audit in the dev group, export requirements with `--no-emit-workspace --no-hashes`, and run the auditor without sync using `--no-deps --disable-pip`. Confirm that the export retains registry dependencies and that the audit can run in a clean environment with no native package or libraries. Commit `fix(ci): run dependency audit without native builds`.
2. **Publication cleanup.** Record a successful POSIX link before temporary-name removal. If cleanup fails in standalone publication before directory sync, report `OUTPUT_IO` with `published_path` and unconfirmed durability. Preserve rollback for paired publication on cleanup failure and the existing PDF sync-failure behavior. Test both outcomes with injected EIO and correct the exit code 6 documentation. Commit `fix(pdf): report published output after cleanup failure`.
3. **Early report errors.** Preserve the original PDF error if writing the early rejection report raises PublicationError. Keep existing-report protection. Test both inspect and invert with a missing report directory and successful rejection reporting. Commit `fix(cli): preserve the original error when reporting fails`.
4. **Bounded auxiliary files.** Reuse the nonblocking regular-file opener. Read at most 4097 bytes for a password and 4 MiB plus one byte for an ICC profile. Preserve password UTF-8 and size diagnostics. Return RESOURCE_LIMIT for an oversized profile and INPUT_IO for FIFO or read errors. Test FIFO without a writer and the size boundaries. Commit `fix(cli): bound password and profile file reads`.
5. **Logging fallback.** On OSError while creating the log directory or opening the file handler, configure stderr logging and emit one warning. Preserve normal file rotation and formatting. Test help and JSON stdout with an unavailable log path. Commit `fix(cli): keep running when file logging is unavailable`.
6. **Corpus run lock.** Use a separate SQLite lock database per run ID. Hold a BEGIN IMMEDIATE transaction with zero busy timeout from JSONL/index recovery to the last write. Return RUN_BUSY if the lock is held. Test contention across processes, intact data, and successful resume after release. Also run `qa-check`. Commit `fix(qa): serialize writers for each corpus run`.
7. **Linear paint grouping.** Partition uses in one pass in `_PagePlanner.plan` while preserving the order within each group. Check plan equivalence for annotation appearances and pattern cells and repeat the 12,000-paint benchmark. Verify that grouping no longer searches the cells list inside the loop. Commit `perf(pdf): group initial-color paint uses in one pass`.

## Progress

### Stage 1 — Linux audit

- Session `01a237d9-d3eb-7102-b98d-9c88138c48e0` (2026-12-02).
- Locked `pip-audit` 2.10.1 in the dev group. The task disables sync in Poe's
  uv executor and in the auditor invocation, and runs only after a successful export.
- The Linux marker check found 133 pinned registry requirements, including all
  direct runtime, dev, and docs registry dependencies. The export excludes the
  workspace packages and the QA group.
- Docker Desktop could not start. The live audit ran on macOS with a fresh
  environment and blocked access to Homebrew qpdf and Little CMS. `nvert-native`
  was absent before and after the audit. The scanner exited 1 after reporting
  86 findings across five existing pins (`certifi`, `filelock`, `pillow`, `pypdf`,
  and `virtualenv`). Those findings blocked the audit at this stage.
- `uv lock --check`, `uv run poe check`, the strict documentation build, and
  whitespace checks passed. The application suite passed 2,877 tests at 95.05%
  coverage. All 301 native Python tests passed. The C++ sanitizer suite skipped
  three budget tests because the sanitizer build has no accounted allocator.
- Next stage is publication cleanup.

### Stage 2 — Publication cleanup

- Session `01a237e3-d712-7460-bd09-7a7dcce2dcd4` (2026-12-02).
- Record the published entry before removing its temporary name. A standalone cleanup
  failure reports `OUTPUT_IO`, the published path, and unconfirmed durability. A
  failed retry can leave the temporary hardlink in place. Paired cleanup failures
  trigger rollback, and a PDF directory sync failure still leaves the PDF visible.
- Six focused EIO and directory sync regressions passed. `uv run poe check` passed
  with 2,880 application tests at 95.04% coverage, 301 native Python tests, and
  C++ checks. The C++ sanitizer suite skipped three budget tests because the sanitizer
  build has no accounted allocator. The strict documentation build and whitespace
  checks passed.
- Next stage is early report errors.

### Stage 3 — Early report errors

- Session `01a237eb-d3a2-7002-aa9e-7fa030a58d9c` (2026-12-02).
- Preserve the original PDF diagnostic when publishing an early rejection report
  raises `PublicationError`. Existing reports remain protected during early rejection.
- The two missing-directory regressions reproduced `OUTPUT_IO` before the fix.
  All nine focused CLI tests passed after the fix, including successful rejection
  reporting for inspect and invert and protection for existing reports.
- `uv run poe check` passed with 2,882 application tests at 95.04% coverage, 301
  native Python tests, and C++ checks. The C++ sanitizer suite skipped three budget
  tests because the sanitizer build has no accounted allocator. The strict
  documentation build and whitespace checks passed.
- Next stage is bounded auxiliary files.

### Stage 4 — Bounded auxiliary files

- Session `01a237f2-dbb6-75f2-bd81-bc8117a8354a` (2026-12-02).
- Password and supplied CMYK profile files use the nonblocking regular-file
  opener and read at most 4097 bytes and 4 MiB plus one byte, respectively.
  Oversized profiles return `RESOURCE_LIMIT`. Non-regular inputs and read
  errors return `INPUT_IO`. Password size and UTF-8 diagnostics are preserved.
- All 25 focused tests passed, including writerless FIFOs, injected read errors,
  short reads, and both file size boundaries.
- `uv run poe check` passed with 2,890 application tests at 95.05% coverage,
  301 native Python tests, and C++ checks. All 301 native Python tests also
  passed after an offline rebuild of the extension. The C++ sanitizer suite
  skipped three budget tests because the sanitizer build has no accounted
  allocator. The strict documentation build and whitespace checks passed.
- Next stage is logging fallback.

### Stage 5 — Logging fallback

- Session `01a237fb-bab6-7333-a901-90b9cf9dd831` (2026-12-02).
- An `OSError` while setting up file logging leaves stderr logging active. The
  startup warning uses the configured format and appears once even when the log
  thresholds are set above `WARNING`. Normal file logging still writes JSON and
  rotates at the configured size.
- Both startup regressions reproduced the crash before the fix. All 14 focused
  tests passed, including help and JSON inspection with an unavailable log path.
  The default text warning and JSON file rotation also passed smoke checks.
- `uv run poe check` passed with 2,892 application tests at 95.04% coverage, 301
  native Python tests, and C++ checks. All 301 native Python tests also passed
  against a freshly rebuilt offline wheel. The C++ sanitizer suite skipped three
  budget tests because the sanitizer build has no accounted allocator. The strict
  documentation build and whitespace checks passed.
- Next stage is the corpus run lock.

### Stage 6 — Corpus run lock

- Session `01a23803-1714-7270-9fe1-536bc2199de4` (2026-12-02).
- Each run holds a zero-timeout `BEGIN IMMEDIATE` transaction in a separate
  SQLite database from before JSONL and index recovery through the final write.
  A competing process for the same run receives `RUN_BUSY`.
- The new regression reproduced the race before the fix. Both focused tests
  passed after the fix. They cover contention before recovery and at the final
  write, byte-for-byte preservation of JSONL and index data during contention,
  independent run IDs, and recovery after release.
- `uv run --group qa poe qa-check` passed with 303 QA tests. `uv run poe check`
  passed with 2,892 application tests at 95.04% coverage, 301 native Python
  tests, and C++ checks. All 301 native Python tests also passed against a freshly
  rebuilt offline wheel. The C++ sanitizer suite skipped three budget tests
  because its build has no accounted allocator. The strict documentation build
  and whitespace checks passed.
- Next stage is linear paint grouping.

### Stage 7 — Linear paint grouping

- Session `01a2380f-d0e1-79b1-a857-e2dbd44c64cd` (2026-12-02).
- Initial-color uses are partitioned once into page and local uses, preserving
  their order within each group. The grouping loop appends each use to one
  list without a membership search.
- Complete plans matched the baseline for annotation appearances with mixed
  page selections and for a colored pattern cell containing a Form. The
  12,000-paint annotation benchmark produced identical plans with 24,000
  patches in all five runs. Median `_PagePlanner.plan` time fell from 1.182 s
  to 0.139 s.
- All 108 focused tests passed. `uv run poe check` passed with 2,892
  application tests at 95.04% coverage, 301 native Python tests, and C++
  checks. All 301 native Python tests also passed against a freshly rebuilt
  offline wheel. The C++ sanitizer suite skipped three budget tests because
  its build has no accounted allocator. The strict documentation build and
  whitespace checks passed.
- All seven stages are complete.

### Audit follow-up

- Raised the security floors and updated only the five affected lock entries:
  certifi 2026.10.18, filelock 4.2.1, Pillow 13.0.0, pypdf 6.21.4, and
  virtualenv 21.14.13.
- The same `poe audit` task passed with zero findings in a fresh macOS environment
  with `nvert-native` absent before and after the run. The separate audit of all
  133 Linux x86_64 registry requirements also passed with zero findings. The
  Linux-targeted locked sync dry run succeeded.
- Docker's engine returned HTTP 503 and Docker Desktop timed out during restart.
  The Linux workflow still needs a live runner for end-to-end verification.
- `uv lock --check`, `uv run poe check`, the application archive build, and the
  strict documentation build passed. The application suite passed 2,892 tests
  at 95.04% coverage, and 301 native Python tests passed. The C++ sanitizer
  build skipped three tests because it has no accounted allocator.
