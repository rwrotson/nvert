# Push readiness

Resolve the dependency audit and native CI blockers before publishing `main`. Verify each stage, record its outcome here, and provide a Conventional Commit message before continuing. The user creates commits.

## Stage 1. Python dependency audit

Raise the transitive `filelock` security floor to `4.5.0` and update only that dependency in `uv.lock`. Verify the lockfile and run the same dependency audit as CI.

Completed. The lockfile resolved `filelock` to `4.5.1`; all other package versions stayed the same. `uv lock --check` passed. The CI audit found 30 known vulnerabilities in the committed `4.2.1` and none in the updated lockfile.

## Stage 2. Pinned native builds

Pin qpdf 12.4.3 and Little CMS 2.20 in CMake, the source installers, installed archive checks, and tests that assert runtime versions. Use the same checksum-verified source releases on macOS, Linux, and Windows. Extend the Linux installer to macOS and use it in each macOS CI job. Set the private installation prefix for pkg-config discovery and macOS library loading. On Windows, register its DLL directory with Python before loading the native extension.

Update the build instructions and remove the extra trailing blank line in `docs/qualification.md`. Check the workflow with actionlint and the shell script with `bash -n`. Run the full local check, strictly build the documentation, and qualify the native and application wheel and sdist on macOS. Check the full diff against `origin/main`. Record Linux and Windows results when CI runs.

The archive checks also exposed a JSON CLI failure with current transitive dependencies. Update pyHanko to 0.38.2 and pyhanko-certvalidator to 0.33.1 to address their published advisories. Scope the DSA warning filter to pyHanko's signing module during CLI execution so error diagnostics remain valid JSON. Local runs of the CI dependency audit and Trivy scan passed. Trivy found no high or critical findings.

On macOS arm64, both packages passed wheel and sdist qualification in clean environments. The native probes confirmed qpdf 12.4.3, Little CMS 2.20, and worker memory enforcement. Both application archives passed the installed CLI scenarios, including JSON collision and rejection diagnostics. All 2,945 application tests passed at 95.06% coverage, and 306 native Python tests passed. Strict docs, actionlint, Bash syntax, and the diff against the current `origin/main` also passed.

C++ format and lint, coverage, and sanitizers passed. Coverage reached 98.75% of lines, 95.17% of branches, and 100% of functions. Three allocator tests were skipped under sanitizers as expected.

The `lowest-direct` environment passed all 2,945 application tests with three workers. The auto-worker run had a single five-second CLI FIFO timeout. All three FIFO cases passed on their own before the full retry.

The local QA check passed strict type checking and all 319 tests.

The first GitHub Actions run (48904724583) passed Linux archive qualification but exposed an incidental RSS ceiling in a probe-retry test. That test now uses the standard worker budget and runs on platforms with per-child peak RSS. The same run exposed qpdf's zero fallback for out-of-range real operands on the macOS runner. Geometry now decodes instruction operands with checked, locale-independent conversion.

The Python CI jobs also exposed an assertion that depended on terminal styling. The help-output test now checks the rendered text with ANSI escapes removed.

The Windows runner built the native dependencies but its CMake module did not recognize the static zlib 1.4 filename. Pass the library path from vcpkg to the isolated builds. Run the native tests and final archive identity check against the built wheel.

The Windows zlib fix let CMake reach qpdf discovery in run 48906273744. qpdf built both its DLL and import library, but neither was included in the selected install components. Install qpdf's default component on Windows and check for both files before building the extension.

Run 48908075076 passed all macOS and Linux jobs, including native archive qualification. Windows built both distributions but the wheel probe exited before reporting a result. Report its stderr on failure, test the Windows wheel before archive qualification, and cache the dependency installation by runner image and installer hash.

Run 48930675809 confirmed the Windows wheel could import and run direct native operations. Isolated operations could not set their memory budget, and the RSS probe watched the venv redirector. Declare the Win32 job API signatures, launch the base interpreter with virtual environment discovery preserved, and recognize fatal Windows worker exit codes. Exercise both RSS and hard limits against the installed package.

[Run 48931738165](https://github.com/rwrotson/nvert/actions/runs/48931738165) passed Linux and Windows native tests and archive qualification. Both native archives reported qpdf 12.4.3, Little CMS 2.20, and enforcement of RSS and hard memory limits on both platforms. Both Windows application archives passed publication rollback. The Windows job restored its dependency cache.
