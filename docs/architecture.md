# Architecture

The command is a thin adapter: it reads arguments, calls a use case, and renders its result. Use cases do not know about Typer, Rich, or configuration.

| Layer | Location | Responsibility | May import |
| --- | --- | --- | --- |
| Services | `nvert/services/` | Use cases, result types, and `PdfError` subclasses with stable rejection codes | Services, pikepdf, and the standard library |
| CLI | `nvert/cli/` | Typer app, options, `AppContext`, error reporting, output | All layers except pikepdf |
| Configuration | `nvert/config/` | `Settings` with defaults in code, loaded from `NVERT_*` and `.env` | Pydantic and the standard library |
| Utilities | `nvert/utils/` | Console, logging, output, stdin, metadata helpers | Configuration and third-party libraries |
| Entry point | `nvert/main.py` | Validate configuration, set up logging, run the app | All layers except pikepdf |

import-linter checks these boundaries with `uv run poe lint-imports`; the contracts are in `pyproject.toml`.

## An invocation through the layers

1. `main()` loads `Settings`. Invalid configuration is printed to stderr and exits with code 2. It then configures logging from `settings.log`.
2. The root Typer callback stores an `AppContext` (settings, console, output format) in `ctx.obj` and applies `--verbose`.
3. An explicit command calls the inspector, planner, and publisher.
   `cli/credentials.py` reads an optional password file or terminal prompt and passes the value
   only through `InspectionPolicy`.
4. Transform commands read and inventory one bounded source snapshot for page selection, planning,
   and input metadata in the report. The publisher checks the current input against the planned
   hash and verifies the output independently before atomic publication.
   With `--pages`, the planner keeps every page in shared-resource routing and edits only selected
   pages; the verifier checks unselected pages against their original colors. With
   `--allow-partial`, page-local blockers remove entire pages before replanning with the same
   source inventory, native interpretation, and content decoder; global resource
   blockers and malformed page trees still reject the request.
5. The command renders a result with `render_output()`: JSON on stdout for `--output-format json`, Rich text otherwise.

## Errors and exit codes

`PdfErrorGroup` (`cli/errors.py`) catches `PdfError` and writes a stable diagnostic to stderr.
For these errors, `--output-format json` leaves stdout empty and writes the diagnostic as JSON.

```json
{"error": {"code": "MALFORMED_INPUT", "message": "..."}}
```

| Exit code | Meaning |
| --- | --- |
| 0 | Complete transformation or verified no-op |
| 2 | Invalid invocation or destination |
| 3 | Unsupported or malformed input; no output |
| 4 | Verified partial output and its report were published |
| 5 | Verification failure; no output |
| 6 | I/O or worker failure. A verified output can already be visible. |

Exit code 4 follows normal result rendering. With `--output-format json`, stdout carries a
result with `status` set to `partial`. A partial dry run exits with code 0 and reports
`planned_partial`.

Unexpected exceptions are not caught and keep their traceback.

## Color transformation

The engine in `services/pdf/` makes verifiable incremental edits. The CLI commands use this
engine.

1. `inspect_bytes` builds an inventory with independent readers (pyHanko and pypdf) and rejects
   malformed or oversized input. It records embedded signatures, which cover only their signed
   revision, and tolerates only byte-checked benign xref quirks (`readers.py`).
2. `native.interpret_document` runs the C++ interpreter of `nvert-native` in bounded worker
   processes. It returns each page's lexical spans, color instructions, paint uses, and blockers;
   it is the only module that imports `nvert_native`.
3. `plan_transform` resolves device, calibrated, ICCBased, Indexed, Separation, DeviceN, and
   tiling-pattern colors in their resource contexts. CMYK colors require a source profile from
   DefaultCMYK, an output intent, or the transform policy; tint functions are evaluated for
   Separation and DeviceN. Selected DeviceGray and DeviceRGB shadings use affine rewrites of
   functions or mesh `/Decode` pairs; other shading cases have explicit blockers. The planner
   applies `Invert`, `Replace`, `SetColor`, or `Background` to the paint uses a `PaintSelector`
   chooses and plans byte patches:
   changed numeric operands, explicit setters for implicit colors, or local set and restore pairs.
   By default, any blocker rejects the whole plan with stable codes. Form XObjects, soft-mask
   groups, Type 3 glyphs, and tiling-pattern cells run as invocations of their page. `routing.py`
   edits a shared stream in place when its uses agree and otherwise routes a use to a clone through a
   copy-on-write `/Resources` dictionary.
   `background.py` classifies each page from the interpreter's geometry facts: an explicit
   background is a provable opaque rectangle fill as the first mark, an implicit one is the
   viewer canvas, and a covering mark that cannot be proven is ambiguous. `Invert` adds a black
   canvas stream before the page contents unless `canvas="preserve"`; `Background` recolors a
   proven background or adds a canvas of its color, and rejects an ambiguous page.
   Indirect shading and function edits are planned as object revisions; direct shadings are
   rewritten in isolated page or Form resource copies. Shading patterns follow the
   path or text selection of the paint that uses them; a direct shading inside a shading pattern
   is revised through its pattern. `blends.py` swaps each non-normal blend mode of inverted
   content for its inversion dual (Multiply and Screen, Darken and Lighten, ColorDodge and
   ColorBurn; the other separable and the non-separable modes are their own duals) in an
   indirect ExtGState or in the `/Resources` of the Form or appearance stream that holds a direct
   one. Other operations keep blend modes; Difference, SoftLight, Exclusion, blend modes in
   subtractive groups, and inversions that keep the canvas or select only some paints are blocked.
   With `TransformPolicy(images="recolor")`, `images.py` recolors qualified Image XObject samples
   and `inline_images.py` recolors qualified inline image data that `scan.cc` located. The default
   `images="skip"` keeps image bytes. `annotations.py` recolors typed annotation and Widget color
   entries (`/C`, `/IC`, `/MK`, `/DA`) and rich text (`/DS`, `/RC`, `/RV`). Under
   `/NeedAppearances true` widgets also obey the rules for viewer-drawn colors. A transformation
   that removes a static XFA form keeps its AcroForm fields and requires selecting all pages.
   The planner rejects background changes on static XFA documents and accepts byte-identical
   background operations. A widget with an appearance that no field tree registers is a static
   annotation. Actions and scripts are accepted unless a
   script names colors, icons, or rich text, or builds code at run time. The native interpreter runs every annotation appearance
   stream after the page content as an `appearance` invocation with its own resources and default
   state, so the page planner edits appearances like Forms. One `IndependentContentDecoder` serves
   every planning stage.
4. `apply_transform` appends one incremental revision, verifies it, and publishes it atomically.
   Publication reuses the frozen source inventory for writing and verification. It inventories
   a changed candidate once and uses the source inventory for a byte-identical candidate.
   Verification applies `max_input_bytes` to the source and `max_output_bytes` to the candidate.
   PDF publication checks `max_output_bytes` before staging any candidate, including
   byte-identical copies from the comment and content publication APIs.
   `verify_transform` checks that only the planned bytes changed and, independently with pypdf,
   that every paint has the color the operation requires while all other instructions are equal.
   `verify_images.py`, `verify_inline.py`, and `verify_annotations.py` check image pixels, inline
   image data, and annotation colors with the verifier's own color model in `verify_common.py`,
   including that every qualified image the operation changes was revised. An import-linter
   contract keeps these modules from importing the planner's image and annotation modules; both
   sides share only syntax in `inline_syntax.py`, `appearance_syntax.py` (default appearance
   strings), `rich_text_syntax.py` (CSS colors in rich text), `action_syntax.py` (action and
   script checks), `blend_syntax.py` (blend mode duals), and `pixels.py`.
   `verify_background.py` repeats the background classification independently, so a canvas is
   accepted only on pages that need one and only as an isolated MediaBox fill.
5. `report.py` serializes inspection, dry-run, rejection, and verified publication records. The
   result report uses the verifier's changed-object list and the candidate inventory checked under
   `max_output_bytes`. PDF and report files are published individually from synced temporary files
   in their destination directories. POSIX uses descriptor-relative links or replacements and syncs
   the directory where supported. Windows uses a same-directory rename for a new file and a
   replacement for overwrite.
   Each destination name has a persistent `.nvert-lock-<hash>.sqlite3` lock file in its resolved
   parent directory. The `.nvert-lock-` prefix is reserved for these files. Leave them in place
   so concurrent nvert processes use the same lock.
   Standalone publications take one lock. A PDF and report publication takes both locks before
   replacing either entry and holds them through cleanup or rollback. Lock contention returns
   `OUTPUT_CHANGED` (exit 6) immediately.
   If reporting fails, rollback only touches entries the operation published whose identity and
   parent directory still match. If an overwrite backup cannot be restored, the failure diagnostic
   identifies the retained backup. A PDF directory sync failure leaves the published PDF visible
   and reports its path with durability unconfirmed. On POSIX, a failure to remove the temporary
   name after linking an output triggers rollback for a PDF and report published together. For
   standalone publication, the destination stays visible and the diagnostic reports its path with
   durability unconfirmed. JSON diagnostics use `published_path` and `durability_unconfirmed`.
   If backup cleanup fails after both files are published, both files remain in place and the
   command returns `OUTPUT_IO` (exit 6). The diagnostic lists the two outputs and the remaining
   backups. JSON diagnostics use `published_paths` and `retained_backup_paths`. Backup cleanup
   after a publication failure preserves the primary diagnostic.
   An inspection error before planning can produce a rejection report with unverified input facts
   set to `null` and no parser payload. Span-local planner blockers carry invocation frames from
   validated native page records. A rejected plan can write its report only to an unused path.
   If that write fails, the CLI returns the first planner blocker and its exit code. A failed
   planned publication can write a redacted rejection report to an unused path. If writing that
   report or an inspection failure report fails, the CLI returns the original PDF error.
