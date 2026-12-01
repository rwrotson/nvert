# Native engine

- The workspace package `packages/nvert-native` uses scikit-build-core and nanobind. A working development environment requires the C++20 toolchain and pinned native libraries listed in [README requirements](../../README.md#requirements).
- `scan.cc` uses libqpdf to decode page content streams and report exact lexical spans, including qualified inline-image data. `interpret.cc` tracks graphics state across page and resource invocations and reports color instructions, paint uses with their defining operators, and stable page blockers. `color.cc` handles matrix/TRC ICC and screen-sRGB conversion with Little CMS. Keep `core.cc` focused on bindings and update `nvert_native/_core.pyi` with binding changes.
- Production callers use `nvert_native.isolated` for scans, interpretations, and color conversions. Keep the work in bounded processes and validate every returned record. See the [PDF engine guide](pdf.md) for the application boundary.
- Follow the Google C++ Style Guide and the package's `.clang-format`, `.clang-tidy`, and `CPPLINT.cfg`. Use `.h` and `.cc`, `#define` guards, the `nvert_native` namespace, Google naming, and include paths relative to `src/`. libqpdf exceptions cross the binding as Python exceptions whose messages start with a stable rejection code. Explain every `NOLINT` at the affected line.

## Checks and builds

- `uv run poe native-test` rebuilds the extension and runs the binding and worker tests in `packages/nvert-native/tests/`.
- `uv run poe cpp-test` runs the GoogleTest suite under `packages/nvert-native/tests/cpp/` with `-Werror`. `uv run poe cpp-check` runs format, lint, coverage, and sanitizer checks. Coverage gates are 98% lines, 95% branches, and 100% functions. See the [task definitions](../../pyproject.toml) for individual tasks.
- `uv run poe cpp-sanitize` runs GoogleTest and a short scanner fuzz run under ASan and UBSan. For a local fuzz run, use `uv run poe cpp-fuzz` with `--seconds`, `--iterations`, or `--seed` as needed. The scanner target uses libFuzzer when available and `fuzz_driver.cc` otherwise.
- Build the native archive with `uv build --package nvert-native` and collect qualification evidence with `uv run --locked --package nvert-native python packages/nvert-native/tools/qualification.py`. See the [development guide](development.md) for CI and release.
