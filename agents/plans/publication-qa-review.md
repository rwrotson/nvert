# Publication and QA review

Implement all ten approved findings sequentially in the same checkout. Use a fresh Codex session and one local English Conventional Commit per stage. The user authorized commit creation and automatic continuation. Include this plan and its index entry in the first commit. Keep unrelated work out of commits. Check Git status and read applicable guides at each stage. Record the session ID, outcome, verification, any skips with reasons, and the next stage before committing. Verify each commit before the next session. Push and deployment are outside scope.

Run targeted regressions and `git diff --check` for every stage, `uv run poe check` after code changes, and `uv run --group docs properdocs build --strict` after documentation or public docstring changes, including this plan. Also run `uv run --group qa poe qa-check` for stage 6.

## Stages

1. **Publication locks.** Use a persistent SQLite lock file per destination name in the resolved parent directory. Derive the key from the normalized entry name without resolving the final entry. Use a zero-timeout `BEGIN IMMEDIATE`. Before either replacement, acquire both locks for a PDF and report in stable order, and hold them through cleanup or rollback. Use the same mechanism for standalone PDF and report publications. Contention returns `OUTPUT_CHANGED` and exit 6. Test two processes, independent names, retry after release, and agreement between the published PDF and its report hash. Document persistent lock files and adjust qualification checks for staging files.
2. **Backup cleanup failures.** Attempt cleanup for both entries. If both files were published, return `OUTPUT_IO` and exit 6 with published and retained backup paths in the message and JSON `published_paths` and `retained_backup_paths`. Preserve the primary diagnostic when cleanup fails during another failure. Test injected EIO, both output contents, diagnostics, and the absence of an inaccurate durability flag.
3. **Rejected plans.** Write their reports only to unused paths. A report failure preserves the first blocker and its exit code. Test successful publication, unavailable report directories, and preservation of previous reports with overwrite. Keep overwrite for successful dry runs.
4. **Path errors.** An input missing before the snapshot opens returns `INPUT_IO` even with an existing destination. Changes or disappearance after opening remain `SOURCE_CHANGED`. Test both cases, preservation of existing destination bytes, and collision checks.
5. **Native path scans.** Open without blocking where supported, require a regular opened file, and keep the read bounded to `max_input_bytes + 1`. Return `INPUT_IO` for nonregular files. Test a writerless FIFO with an external deadline, regular files, symlinks to them, and the input-size boundary.
6. **QA render workers.** Return a batch failure when final worker checks fail with every archive present. Keep the successful prefix and retry later requests after a failure in a partially completed batch. On cancellation terminate and reap the child before removing its directory. Test a failed final check with complete archives, partial results, and cancellation.
7. **Output byte limits.** Check every produced candidate before staging, including byte-identical copies from the comment and content publication APIs. Test exact and one-byte-over limits and preservation of existing output on rejection.
8. **Publication inventory reuse.** In `apply_transform`, reuse the frozen inventory of the same bytes and policy within a single call, with one full inventory per input and candidate. Keep independent structural and semantic checks and existing standalone writer and verifier contracts. Repeat the 500-page benchmark, count inspections, and compare publication and report with baseline behavior.
9. **Windows rollback qualification.** In the installed-application qualification, exercise a real Windows replacement failure at the final report after PDF publication. Check removal of a new output and restoration of an overwritten PDF, previous report contents, and absence of staging and backup files. Verify on a Windows runner or record the unavailable runner and remaining verification.
10. **Native limits documentation.** Describe POSIX CPU limits, Windows wall-clock timeouts, platform-specific memory enforcement on macOS, Linux and Windows, and selection of the default budget from `max_memory_bytes` and `max_rss_bytes`. Verify against code and archive qualification and build the documentation.

## Progress

### Stage 1. Publication locks

- Session `01a23c37-6d58-7bc3-8735-426aac96a583`.
- Added persistent per-name SQLite locks for standalone and paired publication. Paired
  publication acquires both locks in path order and holds them through cleanup or rollback.
  Contention returns `OUTPUT_CHANGED` (exit 6). Reserved the `.nvert-lock-` prefix and updated
  installed-application qualification to check for temporary files and backups.
- Targeted tests passed on macOS, including two-process contention on either destination,
  concurrent publication to separate names, retry, and PDF/report hash agreement. Installed
  application qualification passed for the wheel and sdist using a rebuilt native wheel.
- `git diff --check`, `uv run --no-sync poe check`, and
  `uv run --group docs properdocs build --strict` passed. The full check ran 2,896 application
  tests at 95.05% coverage, 301 native Python tests, and the C++ lint, coverage, and sanitizer
  checks. No required checks were skipped.
- Next stage is backup cleanup failures.

### Stage 2. Backup cleanup failures

- Session `01a23c44-f126-7590-a135-b7d7871ff2d4`.
- Paired publication attempts cleanup for both backups while holding both destination locks.
  If either backup remains after successful publication, the CLI returns `OUTPUT_IO` (exit 6)
  with both published paths and the retained backup paths. An earlier publication failure
  keeps its primary diagnostic.
- Nine targeted CLI tests passed on macOS, covering injected `EIO` for one or both backups,
  the published PDF and its report hash, the retained backup contents, the primary diagnostic,
  and the absence of a durability warning for cleanup failures.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed. The sandbox
  blocked the build dependency download during the native package reinstall. All 301 native
  Python tests passed separately against a freshly compiled CMake binding in an isolated
  environment.
- `UV_NO_SYNC=1 uv run poe check` passed using the installed native package. All 2,900
  application tests passed at 95.04% coverage, and the C++ lint, coverage, and sanitizer
  checks passed. Three allocator tests skipped in the sanitizer build because it has no
  accounted allocator. They passed in the C++ coverage build.
- Next stage is rejected plans.

### Stage 3. Rejected plans

- Session `01a23c4e-de74-78c3-8d25-952162490d68`.
- Rejected plans use create-only report publication and return the first blocker and its exit
  code if report publication fails. Successful dry runs still honor `--overwrite`.
- All 149 CLI tests passed on macOS, covering rejected reports at unused paths, missing report
  directories, existing reports with and without overwrite, and successful dry-run overwrite.
- The package reinstall requires `scikit-build-core==1.1.1`, which was unavailable in the
  offline cache. All 301 native Python tests passed separately against a freshly compiled
  CMake binding in an isolated environment.
- `UV_NO_SYNC=1 uv run poe check` passed using the installed native package. All 2,907
  application tests passed at 95.03% coverage. C++ lint, coverage, and sanitizer checks
  passed. The sanitizer build skipped three allocator tests because it has no accounted
  allocator. All three passed in the coverage build.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is path errors.

### Stage 4. Path errors

- Session `01a23c58-b582-7b13-b5f7-60f121c23880`.
- PDF publication opens and validates the input snapshot before checking for an existing
  destination. A missing input returns `INPUT_IO`, including after CLI planning. Disappearance
  during verification returns `SOURCE_CHANGED`. Hardlink checks use the opened file's identity.
- Publication and CLI regressions passed on macOS, covering both error codes, preservation of
  existing destination bytes, and same-path, symlink, and hardlink collisions.
- The native package reinstall in `uv run poe check` could not fetch `scikit-build-core==1.1.1`
  because the sandbox could not resolve PyPI. All 301 native Python tests passed separately
  against a freshly compiled CMake binding in an isolated environment.
- The offline `UV_NO_SYNC=1 uv run poe check` passed with 2,910 application tests at 95.03%
  coverage and 301 native Python tests using the installed package. C++ lint, coverage, and
  sanitizer checks passed. Three allocator tests skipped in the sanitizer build because it has
  no accounted allocator. All three passed in the coverage build.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is native path scans.

### Stage 5. Native path scans

- Session `01a23c61-9c34-76b2-b329-ce2c5ead6987`.
- The isolated scan opens paths with nonblocking flags where available and checks that the
  opened file is regular before reading. Nonregular inputs return `INPUT_IO`. The snapshot
  reads at most `max_input_bytes + 1` bytes even if the file grows after the size check.
- Six targeted regressions passed on macOS, covering a writerless FIFO, symlinks to regular
  files, the exact limit and one byte over, growth after the size check, missing input, and
  snapshot isolation. Before the fix, the FIFO regression hit its five-second deadline.
- `uv run poe check` passed format, lint, import, and type checks and all 2,910 application
  tests at 95.03% coverage. Its native reinstall stopped because the sandbox could not
  resolve PyPI to fetch `scikit-build-core==1.1.1`. All 304 native Python tests passed
  separately against a freshly compiled CMake binding in an isolated environment.
- `UV_NO_SYNC=1 uv run poe cpp-check` passed separately. The sanitizer build skipped three
  allocator tests because it has no accounted allocator. All three passed in the coverage
  build, which reached 98.74% lines, 95.15% branches, and 100% functions.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is QA render workers.

### Stage 6. QA render workers

- Session `01a23c6a-7621-73c0-b642-15e5e8a9dd56`.
- A final worker failure raises a batch error when all results are present. A partial batch
  keeps the completed prefix, reports the first missing request as failed, and retries the
  later requests in a new worker. Cancellation kills and reaps the child before removing its
  temporary directory.
- Four targeted regressions passed on macOS, covering final memory and exit failures with
  complete archives, partial results and retry, and cancellation. The two final-check cases
  and the cancellation case failed against the stage 5 code.
- `uv run --group qa poe qa-check` passed strict typing and all 306 QA tests.
- `uv run poe check` passed format, lint, import, and type checks and all 2,910 application
  tests at 95.04% coverage. Its native reinstall could not resolve PyPI to fetch build
  dependencies. All 304 native Python tests passed separately against the CMake binding
  built for stage 5 from the same native sources.
- `UV_NO_SYNC=1 uv run poe cpp-check` passed separately. The sanitizer build skipped three
  allocator tests because it has no accounted allocator. All three passed in the coverage
  build, which reached 98.74% lines, 95.15% branches, and 100% functions.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is output byte limits.

### Stage 7. Output byte limits

- Session `01a23c7c-40df-7f32-84a5-4db7206f64e2`.
- The shared PDF publication path applies `max_output_bytes` before staging any candidate.
  The comment, single-stream content, and batch content APIs accept byte-identical copies at
  the limit and return `RESOURCE_LIMIT` one byte above it, preserving the existing destination.
- All 118 publication and transform verification tests passed on macOS. Before the fix,
  all three new no-op cases reached staging with an oversized candidate.
- `uv run poe check` passed format, lint, import, and type checks and all 2,912 application
  tests at 95.03% coverage. Its native reinstall could not reach PyPI. The offline
  `UV_OFFLINE=1 uv run poe native-test` rebuilt the native package using cached build
  dependencies and passed all 304 native Python tests.
- `UV_NO_SYNC=1 uv run poe cpp-check` passed. The sanitizer build skipped three allocator tests
  because it has no accounted allocator. All three passed in the coverage build, which reached
  98.74% lines, 95.15% branches, and 100% functions.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is publication inventory reuse.

### Stage 8. Publication inventory reuse

- Session `01a23c85-37bc-7450-a990-68f7fbfd2fbc`.
- Transform publication passes its fresh source inventory to the writer and the semantic
  verifier. The decoded page limit check shares the changed candidate inventory with the
  semantic verifier and report. A byte-identical candidate reuses the source inventory.
- On the original 500-page synthetic fixture, inspections per publication went from three
  for the source and two for the candidate to one each. The median of five runs went from
  1.296 s to 0.822 s for PDF publication and from 1.267 s to 0.771 s for PDF and report
  publication. All PDF and JSON output bytes matched the baseline with the generated revision
  ID fixed in the benchmark.
- All 181 targeted publication, report, transform verification, and isolation tests passed on
  macOS. Both new inspection-count regressions failed against the stage 7 baseline.
- `UV_OFFLINE=1 uv run poe check` passed format, lint, import, and type checks, all 2,914
  application tests at 95.04% coverage, and all 304 native Python tests following a rebuild.
  C++ lint, coverage, and sanitizer checks passed. The sanitizer build skipped three allocator
  tests because it has no accounted allocator. All three passed in the coverage build.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- Next stage is Windows rollback qualification.

### Stage 9. Windows rollback qualification

- Session `01a23c90-f244-7e71-87f1-f7003d2d089b`.
- Both installed application archives run the Windows rollback scenarios through the existing
  CI qualification job. The probe verifies the new PDF is visible before holding the report
  open for the final replacement. It checks `OUTPUT_IO` and exit 6, removal of a new PDF or
  byte-for-byte restoration of the overwritten PDF, preservation of the prior report, and
  cleanup of staging files and backups.
- Nine targeted CLI rollback tests passed on macOS. Both probe scenarios passed on macOS
  with simulated Windows replacement denial. Installed archive qualification passed for
  the rebuilt wheel and sdist on macOS and reported the Windows scenarios as skipped.
- `UV_OFFLINE=1 uv run poe check` passed format, lint, import, and type checks, all 2,914
  application tests at 95.05% coverage, and 304 native Python tests. C++ lint, coverage,
  and sanitizer checks passed. The sanitizer build skipped three allocator tests because
  it has no accounted allocator. All three passed in the coverage build.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed.
- No Windows runner was available in this session. Both scenarios still need to pass with
  a real replacement failure in the Windows Server 2022 CI job.
- Next stage is native limits documentation.

### Stage 10. Native limits documentation

- Session `01a23c9f-decd-7a30-b9c0-4cbd256f8ab2`.
- Documented the parent wall-clock deadline, the POSIX CPU limit, and memory enforcement on
  macOS, Linux, and Windows. Explained that the hard budget uses `max_memory_bytes` when set
  and falls back to `max_rss_bytes` (512 MiB by default).
- Checked the policy, worker implementations, and archive probe. Twenty targeted native
  worker tests passed on macOS, including simulated Linux and Windows branches. The rebuilt
  native wheel and sdist passed installed archive qualification on macOS. Both rejected the
  child that exceeded 32 MiB RSS and completed PDF inspection with a 512 MiB budget.
  The offline build and archive installs used cached build requirements with build isolation
  disabled.
- `git diff --check` and `uv run --group docs properdocs build --strict` passed. This stage
  changed documentation only, so the full code check was skipped. Linux and Windows runners
  were unavailable in this session. The stage 9 Windows CI verification remains pending.
- All ten implementation stages are complete.
