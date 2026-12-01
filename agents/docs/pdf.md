# PDF engine

- Start with the [architecture and transformation pipeline](../../docs/architecture.md#color-transformation). The [PDF V2 plan](../plans/pdf-v2-plan.md) defines the preservation contract and implementation decisions. Read the sections relevant to the change.
- Edit PDF objects and operators directly. Preserve the incremental publication and independent verification guarantees in the plan.
- Route native calls through `src/nvert/services/pdf/native.py`, the sole application importer of `nvert_native`. Read the [native guide](native.md) when changing that boundary.
- Keep verifier modules independent of the planner's image and annotation modules. Import-linter enforces this boundary. Shared syntax and sample handling belong in modules such as `inline_syntax.py`, `appearance_syntax.py`, and `pixels.py`.
- Use `resolved_get` from `entries.py` for pypdf dictionary values and `unresolved_get` when the indirect reference itself matters. `DictionaryObject.get` leaves indirect references unresolved. `tests/services/pdf/test_entries.py` rejects `.get("/...")` in PDF services.
- Keep inline-image key, color-space, filter, and depth names in the native tables in `scan.h`. The binding exposes them through `_core.inline_header_names`, and `inline_syntax.py` reads them through `native.inline_header_names`. `test_inline_agreement.py` checks that the parsers accept the same headers.
