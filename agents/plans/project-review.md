# Project review

Implement all ten approved review items in separate Codex sessions, one at a time in the shared checkout. The order follows the dependencies between file reading, snapshot reuse, and coverage.

Before each stage, check Git status and read the applicable guides. Preserve existing changes. Run targeted regression checks and `uv run poe check` after code changes. Run `uv run --group docs properdocs build --strict` after changes to documentation or public docstrings. Record the session, outcome, verification, any skips with reasons, and the next stage here. Send the one-line English Conventional Commit message after each verified stage. The user authorized automatic continuation on 2026-12-02 and creates commits.

## Stages

Implementation checklist complete. All ten review items were implemented and verified locally.
Windows CI confirmation for review item 2 remains pending.

1. **Review item 1 — Publication rollback.** Record each successful link or replace before directory sync. Check the published entry and parent identity immediately before rollback. Back up dangling symlinks, preserve a backup if restoring it fails, and include its path in the diagnostic. Cover a concurrent report collision, a replaced PDF, failed restore, and a sync failure after publication. Preserve the existing `published_path` diagnostic for a PDF directory sync failure.
2. **Review item 2 — Windows file operations.** Open ordinary inputs in binary mode with Windows-compatible flags. Stage and sync the verified bytes in the destination directory. Use `os.rename` without overwrite and `os.replace` with overwrite. Keep descriptor-relative operations on POSIX. Exercise installed inspection, transformation with report, collision, and overwrite in the existing archive qualification. Record Windows CI confirmation separately when it runs.
3. **Review item 7 — FIFO input.** Use the shared bounded regular-file reader in the planner. Exercise a FIFO with no writer through the CLI and assert timely `INPUT_IO` with exit code 6.
4. **Review item 4 — One input snapshot.** Add a service entry point for the CLI that reads and inventories the PDF once, passes the inventory page count to range parsing, and returns the plan with its inventory. Preserve the public planning signatures, exit code 2 for invalid ranges, and the publication hash check. Exercise replacement of the path after planning. Dry-run metadata must describe the planned snapshot and publication must reject the changed input.
5. **Review item 5 — Signature status.** Derive `signatures_invalidated` from the input inventory and whether published bytes changed. Check text and JSON for signed input with and without a report, including byte-identical output and dry-run.
6. **Review item 6 — Report output limit.** Pass the verified candidate inventory internally to report publication under `max_output_bytes`. Keep public result types and JSON schema. Test output between the input and output limits and output exceeding the latter.
7. **Review item 8 — Hex color validation.** Require `#` followed by six ASCII hex digits. Check that whitespace, wrong length, and non-hex digits return code 2, and both letter cases are accepted.
8. **Review item 9 — Bounded snapshot hashing.** Replace full repeated reads in `_check_snapshot` with hashing in blocks of at most 1 MiB. Keep every check point and the size and identity checks. Repeat the 64 MiB memory measurement and test detection of changed size and content.
9. **Review item 3 — Coverage gate.** Set report precision to two decimal places and keep the 95% threshold. Confirm that a saved 94.99% run exits nonzero and that two randomized `poe test` runs pass with the regression tests. Add focused tests for uncovered publication branches if needed. Document that the threshold combines statement and branch coverage.
10. **Review item 10 — CLI documentation.** Add examples of `--pages` and `--allow-partial --report` to Getting Started and document status 4 for published partial output in the architecture guide. Verify the examples against the CLI.

## Progress

### Review item 1 — Publication rollback

- Session `01a2337d-fd01-7570-a16a-1666ea870d03` (2026-12-02).
- PDF and report publication record each installed entry before directory sync. Rollback checks
  the entry and parent directory identities. Failed restoration retains the backup and identifies
  it in the diagnostic. PDF directory sync failure still leaves the PDF visible and reports
  `published_path` with durability unconfirmed.
- The 151 targeted tests passed. Regressions cover a concurrent report collision, PDF entry
  replacement, parent directory replacement, dangling symlink restoration, failed restoration,
  and PDF and report sync failures.
- `uv run poe check` passed using the existing environment and an isolated offline uv cache.
  The application suite passed 2,840 tests at 95.00% coverage, and the native Python suite passed
  301 tests. A separate offline wheel rebuild also passed all 301 native Python tests against
  the rebuilt wheel.
- C++ coverage passed at 98.74% lines, 95.15% branches, and 100% functions. The C++ sanitizer suite
  passed with three allocator tests skipped because the sanitizer build has no accounted allocator.
- The strict documentation build and `git diff --check` passed.
- Next stage is review item 2, Windows file operations.

### Review item 2 — Windows file operations

- Session `01a23397-4563-7662-b18f-7d5632b430e9` (2026-12-02).
- Windows input uses binary flags. Windows publication stages and verifies bytes in the
  destination directory, then uses a same-directory rename or replacement. POSIX publication
  retains descriptor-relative operations. Rollback and cleanup check publication identities.
- The targeted inspection, publication, report, and CLI tests passed on macOS, including tests
  that exercise the Windows file-operation path. The installed application wheel and sdist passed
  archive qualification on macOS using a freshly rebuilt native wheel. The archive probe checks
  inspection, transformation and report publication, destination collisions, and overwrite.
- The session recorded exit code 0 for `uv run poe check`, strict documentation build, and the
  targeted test run before it hit the usage limit. The coordination session recorded the result.
  Windows runner confirmation is pending the existing Windows CI job.
- Next stage is review item 7, FIFO input.

### Review item 7 — FIFO input

- Session `01a23499-bf21-7092-890f-a4fa774b0e7b` (2026-12-02).
- Planning and inspection now use the same bounded regular-file reader. The CLI regression
  reproduced a five-second timeout before the fix and now confirms `INPUT_IO`, exit code 6,
  and no output PDF for a FIFO with no writer. The test skips on platforms without `os.mkfifo`.
- All 205 targeted CLI, inspection, and planner tests passed on macOS. Targeted Ruff, all seven
  import contracts, mypy, strict documentation build, and `git diff --check` passed.
- `uv run poe check` passed formatting and stopped at the pre-existing Ruff `PT011` failure in
  `tests/services/pdf/test_publish.py:886`. The remaining checks ran individually.
- The coordination session narrowed that assertion to `EBADF`. Repository-wide Ruff and the
  affected directory-stat failure test then passed.
- The application suite passed 2,852 tests at 95.02% coverage. All 301 native Python tests passed.
- C++ formatting, lint, coverage, and sanitizer checks passed. Coverage was 98.74% for lines,
  95.15% for branches, and 100% for functions. The sanitizer build skips three budget tests
  because it has no accounted allocator.
- Next stage is review item 4, one input snapshot.

### Review item 4 — One input snapshot

- Session `01a234a0-e0fb-79e1-8d23-209d6e0fa249` (2026-12-02).
- The CLI plan and its inventory now come from one bounded source snapshot. Page range validation
  uses that inventory's page count and still exits with code 2 for invalid ranges. The existing
  public planning signatures and the publication hash check are preserved.
- CLI regressions count one planning read and inventory, replace the path after planning, and
  confirm the dry-run report uses the original hash. Publication rejects the replacement with
  `SOURCE_CHANGED`, writes a rejection report for the planned input, and leaves no output PDF.
- All 276 targeted CLI and PDF service tests passed. After the test import adjustment, all
  12 focused CLI cases passed. The application suite passed 2,853 tests at 95.04% coverage.
  All 301 native Python tests passed.
- `uv run poe check`, the strict documentation build, and `git diff --check` passed. The C++
  sanitizer build skipped three budget tests because it has no accounted allocator.
- Next stage is review item 5, signature status.

### Review item 5 — Signature status

- Session `01a234aa-8c49-7bc0-8e42-e6ba5c451817` (2026-12-02).
- The CLI sets `signatures_invalidated` when the input inventory contains signatures and the
  published bytes differ from the input. Text uses the same status, and the optional report
  retains its existing schema.
- The signed-PDF regression reproduced four failures before the fix. All 123 targeted tests pass,
  including text and JSON for changed output, byte-identical copies, and dry runs, each with and
  without a report.
- `uv run poe check` passed formatting, lint, import contracts, mypy, and both Python suites.
  The application suite passed 2,865 tests at 95.03% coverage. All 301 native Python tests passed.
- A session restart interrupted `poe check` during C++ lint. The separate `uv run poe cpp-check`
  rerun passed formatting, lint, coverage, and sanitizers. C++ coverage was 98.74% for lines,
  95.15% for branches, and 100% for functions. The sanitizer build skipped three budget tests
  because it has no accounted allocator.
- The strict documentation build and `git diff --check` passed.
- Next stage is review item 6, report output limit.

### Review item 6 — Report output limit

- Session `01a234b5-c25f-7750-9488-64a1a68b7bb6` (2026-12-02).
- Report publication uses the verifier's candidate inventory under `max_output_bytes`.
  The public result types and JSON schema are preserved.
- The regression reproduced the original failure at the output limit when the candidate
  exceeded the input limit. It now confirms publication and report metadata at the exact
  output limit, plus `RESOURCE_LIMIT` and no published files one byte below that limit.
- All 275 targeted tests and the strict documentation build passed. The application suite
  passed 2,866 tests at 95.03% coverage. All 301 native Python tests passed.
- `uv run poe check` and `git diff --check` passed. The C++ sanitizer suite skipped three
  allocator budget tests because the sanitizer build has no accounted allocator.
- Next stage is review item 8, hex color validation.

### Review item 8 — Hex color validation

- Session `01a234bc-c8df-7df2-960b-6375448b6ff7` (2026-12-02).
- The CLI requires `#` followed by six ASCII hex digits. The regressions reproduced exit code 1
  for colors with spaces or tabs. Invalid colors now exit with code 2 and publish no output.
- All 114 CLI tests and all 11 focused tests passed. The focused cases cover whitespace, wrong
  lengths, a missing `#`, non-hex characters, a fullwidth digit, and both ASCII letter cases.
- `uv run poe check`, the strict documentation build, and `git diff --check` passed. The
  application suite passed 2,875 tests at 95.04% coverage, and all 301 native Python tests passed.
- C++ coverage passed at 98.74% lines, 95.15% branches, and 100% functions. The C++ sanitizer
  suite skipped three budget tests because the sanitizer build has no accounted allocator.
- Next stage is review item 9, bounded snapshot hashing.

### Review item 9 — Bounded snapshot hashing

- Session `01a234c3-9111-7a20-9110-b47818a2b541` (2026-12-02).
- Publication hashes source rechecks in blocks of at most 1 MiB. All four checkpoints retain
  their identity and exact-size checks, including a one-byte probe for growth.
- The new regression reproduced a read request above 1 MiB before the fix. All 187 targeted
  publication, report, and CLI tests passed. The focused cases validate a multi-block hash and
  reject shorter, longer, and same-length changed bytes with stable descriptor metadata.
- With the original 64 MiB snapshot held in memory, `tracemalloc` measured 64.00 MiB in peak
  additional Python allocations across four rechecks before the change and 2.00 MiB after it.
- `uv run poe check`, the strict documentation build, and whitespace checks passed. The
  application suite passed 2,877 tests at 95.04% coverage, and all 301 native Python tests passed.
- C++ coverage passed at 98.74% lines, 95.15% branches, and 100% functions. The C++ sanitizer
  suite skipped three budget tests because the sanitizer build has no accounted allocator.
- Next stage is review item 3, the coverage gate.

### Review item 3 — Coverage gate

- Session `01a234cc-cbb6-7aa2-9916-89e29cf117d2` (2026-12-02).
- The application gate keeps the 95% threshold and evaluates combined statement and branch
  coverage with two decimal places. The developer guides describe the combined metric.
- The 94.99% boundary replay used saved historical coverage with a matching `HEAD` archive
  and a measured inline-image parser branch to reproduce the original totals. The old setting
  displayed 95% and exited 0. The current setting displayed 94.99% and exited 2.
- All 73 targeted publication and report tests passed. The application suite run by
  `uv run poe check` passed 2,877 tests at 95.05% coverage (seed `2171221596`). Both
  standalone `uv run poe test` runs passed 2,877 tests at 95.04% (seeds `2176428935`
  and `482166116`). The existing regression tests met the gate in all three runs.
- `uv run poe check`, the strict documentation build, and `git diff --check` passed.
  All 301 native Python tests passed. C++ coverage was 98.74% for lines, 95.15% for
  branches, and 100% for functions. The C++ sanitizer suite skipped three budget tests
  because the sanitizer build has no accounted allocator.
- Next stage is review item 10, CLI documentation.

### Review item 10 — CLI documentation

- Session `01a234d3-fbb5-7360-9e6e-81f33cd74dda` (2026-12-02).
- Getting Started shows page selection and partial publication with a report. The architecture
  guide lists exit code 4 for a verified partial publication and describes the result statuses.
- Both examples ran through the CLI against generated PDFs. Page selection exited 0 and changed
  only pages 1, 3, 4, and 5. Partial publication exited 4, changed page 1, and wrote a report
  identifying the blocker on unchanged page 2. The CLI smoke test used a temporary log directory
  because the sandbox blocks writes to the default log directory.
- All 19 targeted CLI tests, `uv run --group docs properdocs build --strict`, and whitespace
  checks passed. `uv run poe check` was skipped because this stage changed only documentation.
- Final stage complete.
