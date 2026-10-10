# nvert native reader

This workspace package exposes a bounded Python interface to libqpdf and Little CMS 2.
The current `inspect_file(path)` record reports PDF version, page count, an approximate
indirect-object count, encryption status, and native library versions. Color transformation
and lexical spans are not implemented in this package yet.

Build prerequisites are a C++20 compiler, CMake, Ninja, pkg-config, libqpdf 12.4.2 or newer,
and Little CMS 2.19 or newer. The isolated Python build pins nanobind 2.15.0 and
scikit-build-core 1.1.1.

From the repository root, build and test with:

```bash
uv build --package nvert-native
uv run --package nvert-native --with pytest pytest -q -n 0 packages/nvert-native/tests
```
