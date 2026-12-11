# Qualification and viewer coverage

nvert edits PDF objects and operators and verifies each published revision. `--dry-run` reports
whether the requested edit is supported before writing an output. The default is strict: an
unsupported requested edit rejects the output. `--allow-partial --report` can skip whole pages
when their dependencies can be isolated.

## Feature coverage

| Area | Qualified behavior | Current boundary |
| --- | --- | --- |
| Solid paints and text | Invert, replace, and set qualified DeviceGray, DeviceRGB, and profile-aware colors in page content, Forms, and supported Type 3 glyphs. | Unknown required profiles and unsafe shared resources block publication. |
| Canvas and background | Invert the implicit white canvas, preserve it on request, or set a proven page background. | Ambiguous background geometry blocks the edit. |
| Complex colors | CalGray, CalRGB, Lab, ICCBased, Indexed, Separation, DeviceN, tiling patterns, and qualified functions and shadings have operator-level contract checks. | A selected CMYK color needs a source profile. Unsupported function maps, sharing, and rendering states block the edit. CalGray pixel rendering remains unqualified in PDFium and MuPDF. |
| Images | `--images skip` preserves image data, including CCITT/JBIG2 inline data with a bounded outer filter. `recolor` handles qualified lossless, 16-bit Gray/RGB, 8-bit Lab/CMYK, direct and named Indexed inline, mask, and Gray/RGB JPEG cases while checking samples and coverage. Qualified 1-bit CCITT/JBIG2 XObjects can invert, take a neutral set color, or replace a black/white endpoint by changing `/Decode` without changing compressed data. Named inline images in Forms qualify when the Form owns a supported color resource. | JPX, CCITT/JBIG2 pixel rewriting, inherited named inline resources in Forms, standalone inline CCITT/JBIG2, many filter chains, nonopaque matte masks, and other unqualified image cases block recoloring. |
| Annotations | Appearance streams are interpreted and recolored like Forms, together with the annotation's typed colors (`/C`, `/IC`, `/MK`, `/DA`) and rich text colors (`/DS`, `/RC`, `/RV`), also in encrypted files. `/NeedAppearances true` is accepted under the rules for viewer-drawn colors, a static XFA form is removed in favor of its AcroForm fields, and actions are accepted unless a script names colors, icons, or rich text, or builds code at run time. | Dynamic XFA forms, color-changing scripts, CMYK `/DA` colors without a source profile, rich text named colors and properties other than `color`, rich text inherited from a parent field, beveled or inset widget borders, and appearances shared by uses that need different edits block the edit. |
| Transparency | Constant alpha, soft masks, and groups in device, calibrated, and ICCBased spaces. Inversion swaps blend modes for their duals (Multiply and Screen, Darken and Lighten, ColorDodge and ColorBurn) and keeps self-dual modes. | Difference, SoftLight, and Exclusion, blend modes in CMYK groups, and inversions that keep the canvas or select only some paints block the edit. A CMYK or calibrated page group takes only a black or white canvas. |
| Credentials and signatures | Qualified encrypted PDFs (RC4 40- and 128-bit, AESV2, AESV3, any consistently named crypt filter, encrypted or unencrypted metadata) can be inspected with a supplied password and transformed when the user password is empty. Signed PDFs, including certified ones, are transformed after their signed revision, with a report warning. | Transformation requiring a nonempty password is blocked. Signatures do not cover the output, and widget colors of FieldMDP-locked fields are not changed. |

This table describes the qualified subset; it does not promise that every document using a listed
feature can be changed. The planner checks the actual object graph and reports a stable blocker
when it cannot prove the requested edit safe.
Selected paints, shadings, and recolored images with active nonidentity `/TR` or `/TR2`
transfer functions block the edit. The planner tracks transfer functions through graphics state
and resource scope.

Shading verification independently checks object structure and the requested affine rewrite.
The planner and verifier share the PDF function evaluator; separate expected-value and raw-object
tests cover that common dependency.

## Automated viewer matrix

The local `release-matrix` task invokes the installed CLI on fourteen synthetic PDFs and compares each
result against an independently drawn expected PDF. It checks incremental publication, the
verified report, geometry and coverage (T1), and exact expected pixels. The solid fixture has a
full-page gray fill and a white foreground rectangle; its inversion also runs the T2 oracle. The
mixed fixture adds text, a Form XObject, an RGB image, and a URI link. Its inversion recolors image
samples. An independent pypdf read checks text, page geometry, link URI, and title preservation.
The annotation fixture adds a visible Square appearance and checks its `/C` color and rectangle.
It covers invert, replace, and set; background rejects this painting appearance by design. The
rotated fixture has a nonzero `/MediaBox`, a smaller `/CropBox`, and `/Rotate 90`; an independent
read checks their preservation. Its inversion also runs T2. The alpha fixture paints an overlapping
path with constant `/ca 0.5` and checks that the graphics state and coverage survive recoloring.
It covers invert, replace, and set. The shared-Form fixture has two pages that use one Form XObject;
the matrix checks both pages, the shared resource reference, and independently drawn expected colors.
The colored tiling-pattern, axial-shading, radial-shading, and lattice-mesh fixtures exercise
inversion through independently drawn cells, function endpoints, and mesh decoding; the shading
checks also preserve coordinates, extension, and domain. The uncolored tiling-pattern fixture
changes only the `scn` components of a `[/Pattern /DeviceRGB]` space and preserves the cell program.
The ICCBased and Indexed fixture inverts a white matrix/TRC ICC paint to black and selects the
inverted entry of an unchanged palette. The Type 3 fixture recolors a colored glyph's own color
operator and the text color of an uncolored glyph while preserving the font matrix, bounding box,
widths, encoding, and the rest of each glyph program. The soft-mask image fixture checks recolored
RGB samples while preserving its four alpha samples. T2 is marked skipped for mixed-image,
soft-mask image, annotation, alpha, pattern, shading, ICCBased and Indexed, and Type 3 inversion;
these use independently drawn expected pixels. Solid, mixed, rotated, and shared-Form fixtures cover
all four color commands. All supported cases run at 72, 144, and 300 DPI in each available engine.

| Viewer engine | 72 DPI | 144 DPI | 300 DPI | Scope |
| --- | --- | --- | --- | --- |
| PDFium 156.0.8076.0 (`pypdfium2` 5.14.0) | 34/34 pass | 34/34 pass | 34/34 pass | Fourteen CLI fixtures, including both shared-Form pages |
| MuPDF 1.28.2 | 34/34 pass | 34/34 pass | 34/34 pass | Fourteen CLI fixtures, ICC disabled |
| Poppler 26.10.0 (`pdftocairo`) | 34/34 pass | 34/34 pass | 34/34 pass | Fourteen CLI fixtures with transparent Cairo PNG output |
| PDF.js 6.4.299 (Node 26.12.1, Canvas 1.0.13) | 34/34 pass | 34/34 pass | 34/34 pass | Local Node display-layer render of fourteen CLI fixtures |
| PDFKit 1451.5.3 (macOS 26.5.1) | 34/34 pass | 34/34 pass | 34/34 pass | Local PDFKit page drawing through a Swift helper |
| macOS Preview, Adobe Reader, mobile viewers | Pending | Pending | Pending | Manual release checks pending |

The 510 automated cases above passed on macOS arm64 on 2026-10-28. The broader local synthetic
suite covers other image types, annotations, complex patterns and shadings, and supported cases in PDFium and
MuPDF; it is separate from this release matrix. The external corpus result below covers all five
engines on the first page of each locked PDF. The
PDF.js result uses the Node display layer, not a browser's viewer interface. The PDFKit result uses
Apple's [page drawing API](https://developer.apple.com/documentation/pdfkit/pdfpage/draw%28with%3Ato%3A%29),
not Preview's user interface.
No universal viewer equivalence is claimed.

## Installed archive qualification

The macOS native CI lane builds the native and application distributions and probes each archive
from a fresh environment outside the checkout. A Linux lane is configured on Ubuntu 24.04 with
checksum-verified qpdf 12.4.2 and Little CMS 2.19.1 source builds. It checks the installed native
wheel and source archive, the application wheel and source archive, native Python tests, and hashes
of the linked libraries, licenses, extension, and archives. The Linux wheel uses external shared
libraries from the build environment. A Windows Server 2022 lane is also configured with
checksum-verified qpdf and Little CMS source builds and external DLLs. Neither the Linux nor
Windows lane has yet been observed passing in CI.
Application archive qualification exercises installed CLI inspection and transformation with
reports, checks that collisions preserve existing files, and verifies explicit overwrite of both
the PDF and report. On Windows, it also holds the final report open during replacement after
the PDF has been published. It checks that rollback removes a new PDF or restores a previous
PDF, preserves the previous report, and removes staging files and backups.

Native archive qualification checks that both installed archives reject a child exceeding a 32 MiB
resident memory limit and records whether isolated PDF inspection can run with a 512 MiB worker
memory budget. On macOS, GoogleTest also exercises the accounted malloc zone, and a native worker
test checks that a 64 MiB allocation budget blocks a 512 MiB allocation.

Run the matrix locally with the optional QA dependencies:

```bash
uv run --group qa poe release-matrix
uv run --group qa poe release-matrix --with-poppler
uv run --group qa poe release-matrix --with-poppler --with-pdfjs
uv run --group qa poe release-matrix --with-poppler --with-pdfjs --with-300-dpi
uv run --group qa poe release-matrix --with-poppler --with-pdfjs --with-pdfkit --with-300-dpi
```

The JSON artifact stays in the ignored `qa-reports/release-matrix.json`. It records the operating
system, Python and package versions, input/output/expected hashes, renderer binary and font hashes,
render settings, protected-property readings, and each check result. Renderer runs are local only;
CI does not install the QA
group or execute this task. The Poppler run requires `pdftocairo` on `PATH`; on macOS it can be
installed with `brew install poppler`. The PDF.js run requires Node.js and its locked local
packages:

```bash
npm ci --prefix qa/pdfjs --ignore-scripts
```

The Node dependencies stay under ignored `qa/pdfjs/node_modules/`. Their exact versions and
integrity hashes are in `qa/pdfjs/package-lock.json`.
The PDFKit run requires macOS and the compiled Swift helper described in
`qa/pdfkit/README.md`. Its binary stays in ignored `qa/pdfkit/build/`.

For manual viewer checks, add `--export-dir qa-reports/viewer-fixtures-YYYY-MM-DD` to the matrix
command. The new directory contains the source, transformed, and independently drawn expected PDFs;
the CLI reports; the automated matrix; `manifest.json` and `SHA256SUMS` for integrity; and a blank
`README.md` checklist for Preview, Acrobat Reader, and a representative mobile viewer. Choose a
new directory for each run: an existing package is never overwritten. The package records no
manual result until a reviewer opens the files and fills the checklist.

For a selected corpus, opt into all five renderers on macOS with:

```bash
uv run --group qa poe corpus-run --tier smoke --checks structure,render \
  --engines pdfium,mupdf,poppler,pdfjs,pdfkit
```

The corpus runner repeats each original in separate workers and compares every available engine
with its own output. T3 drift checks every pair of selected engines; a failed render skips only
the affected pairs. Engine selection and binary hashes are part of the run identity, so changing
the selection starts a separate resumable JSONL run. The four-engine path has a local synthetic
end-to-end test, and a five-engine fixture passes all ten pairwise T3 checks. `--sha-file FILE`
reruns only the lock files it names, one SHA-256 per line; the subset is part of the run identity.
Only one process can write to a run at a time. If `corpus-run` reports `RUN_BUSY`, retry after the
active process finishes to resume the same run.
`corpus-minimize` applies the same T2 rule as the corpus run: only pages that the independent
classifier marks simple must match, so a skipped image never reproduces a T2 failure.
Use the failed record's renderer and DPI when reproducing a check. Select one renderer with
`--engine`, or pass the two renderers in a T3 record to `--engine-pair` in the same order.
The default T3 pair is PDFium and MuPDF. For inversion, pass the run's `--images` and
`--cmyk-conversion` values if they differ from `skip` and `profile`. The minimizer's JSON
report records the renderer or T3 pair and both inversion policy values.

```bash
uv run --group qa poe corpus-minimize <sha256> <page> --check invert --tier T3 \
  --engine-pair poppler,pdfjs --dpi 144 --images recolor --cmyk-conversion formula
```

A local five-engine run on 2026-10-27 covered the first page of each of the 300 locked smoke PDFs
at 72 and 144 DPI with `--images skip`. It recorded 129 PASS files, 160 REJECTED files,
and 11 FAIL files. Ten FAIL files had unavailable original renders. The remaining malformed file
initially crashed content classification; a targeted rerun after the guard classified its content
and recorded unavailable original renders. The aggregate run had no T1, T2, or T3 FAIL records:
3,580 T1 and 7,140 T3 comparisons passed, while 20 T3 comparisons skipped because the engines
disagreed on the original dimensions. Of 1,290 T2 records, 935 passed the strict color oracle;
355 were observation-mode passes that retain measured deviations. This first-page lane does not
qualify the remaining pages or replace a full external five-engine corpus run. The run and its
HTML/JSON report stay under the ignored local `qa-reports/corpus-five-engine/runs/` directory.

A local five-engine run on 2026-10-29 covered the first page of each of the 5,000 locked full-tier
PDFs at 144 DPI with `--images skip`, using PDFium 156.0.8076.0, MuPDF 1.28.2, Poppler 26.10.0
(`pdftocairo`), PDF.js 6.4.299 (Node 26.12.1, Canvas 1.0.13), and PDFKit 1451.5.3 (macOS 26.5.1).
That run exposed a verifier false positive, now fixed: qpdf copies inherited page attributes into
new in-memory objects whose numbers differ between revisions, and those entries now compare by
value. The 222 files whose result changed from the previous two-engine run were rerun on the fixed
code, and the one file that crashed a worker was rerun after the archive fix below. Combined, the
run recorded 3,032 PASS files, 1,892 REJECTED files, and 76 FAIL files.
Sixty-one FAIL files had at least one unavailable original render: PDFKit could not render 42 of
the originals, Poppler 30, MuPDF 21, PDF.js 16, and PDFium 6. The remaining 15 files hold all
7 T1, 6 T2, and 45 T3 FAIL records; 36,934 T1, 15,250 T2, and 73,691 T3 comparisons passed, and 274 T3
comparisons skipped. Each of the 15 files was reduced to a renderer behavior, not an nvert output
error:

| Files | Cause |
| --- | --- |
| 9 | CIE-based colors (CalGray, CalRGB, ICCBased) convert to sRGB differently per engine. A one- or two-level gap on light originals grows to three to six levels on their dark inverses, where the sRGB curve is steeper; the output matches the exact inverse in at least one engine. |
| 2 | Poppler, PDF.js, and PDFKit do not clip a CropBox larger than the MediaBox, so the area outside the MediaBox has no canvas. |
| 1 | PDFium renders opaque soft-masked images with 253 coverage, so the backdrop shows two levels through after it changes from white to black. |
| 1 | Poppler's Cairo backend erases the backdrop under a knockout group that contains a soft mask; its Splash backend does not. |
| 1 | Only MuPDF draws a damaged JBIG2 stencil, which shows only after inversion; PDFium, Poppler, and PDF.js discard it. |
| 1 | PDFium and MuPDF differ by 12 pixels in the edge column where a CCITT scan meets the page edge. |

The harness itself needed two fixes during the run. PDFKit pages with a nonzero box origin or a
quarter-turn rotation are now placed like the other engines, and PDF.js loads its WebAssembly
image decoders, without which CCITT, JBIG2, and JPX images rendered blank. A render worker killed
mid-write now leaves no partial result archive. The run and its report stay under the ignored
local corpus directory.

The opt-in `--cmyk-conversion formula` was measured on 2026-10-29 against the 171 full-tier files
rejected only for `MISSING_SOURCE_PROFILE`, on the first page and the same five engines at 144 DPI.
The formula let 62 of them publish; 85 stopped at `UNSUPPORTED_COLOR_CHANGE`, mostly overprint and
color space changes, and 24 at other existing blockers. Fifty of the 62 matched the expected
pixels in every engine. The other 12 matched exactly only in MuPDF, which runs with ICC disabled
and uses the formula itself; PDFium, Poppler, PDF.js, and PDFKit each convert DeviceCMYK their own
way and differed from the expected pixels by up to 71 levels. This confirms that formula results
are approximate outside formula-based renderers.

On 2026-10-29 the planner began expressing colors that a component operator cannot write in its
own space, such as inverses outside an ICCBased profile or beyond one Separation tint, with a
device setter before each paint and a restore of the original space and components after it.
The 141 full-tier files rejected only with `UNSUPPORTED_COLOR_CHANGE` were rerun on the same five
engines; 120 now publish, 17 still report the code from another cause, and 4 stop at
`AMBIGUOUS_BACKGROUND`. Every T1 and T2 comparison passed. Five files have T3 drift of 3 to 12
levels between engines, the CIE conversion class above. Of the 85 formula-mode CMYK files with
that code, 17 now publish and 66 remain blocked by overprint; their T3 drift of 28 to 53 levels is
the formula approximation. MuPDF logs adjacent text of one color as one vector entry, so the
geometry tier now compares only non-text vector boxes and leaves text to its character boxes.

Also on 2026-10-29 the native interpreter began running every annotation appearance stream after
the page content, with its own resources and default state, so the page planner recolors
appearances like Forms and the annotation's typed colors follow them. The 321 full-tier files
whose first rejection was `UNSUPPORTED_ANNOTATION_APPEARANCE` were rerun on the same five engines:
188 now publish, and 131 stay rejected for other reasons. `UNSUPPORTED_ANNOTATION_COLOR` covers 88
of them: `/NeedAppearances true`, XFA, JavaScript actions, rich text, and `/DA` strings that are
unparseable or would need rewriting in an encrypted file. Blend modes block 19 files and other
codes the rest. No file crashed, and every T1 and T2 comparison passed. Two files have T3 drift:
3 levels of antialiasing along substituted-font text rows, and up to 127 levels on 84 pixels at
the edges of a Highlight annotation without an appearance stream, which each viewer draws itself.

The 131 files still rejected after that change were rerun on the same five engines after the
planner learned to swap blend modes for their inversion duals, accept CMYK, ICCBased, and
calibrated groups, `/NeedAppearances true`, static XFA forms, actions whose scripts do not touch
colors, rich text colors, widgets outside the field tree, and invisible annotations, and after the
writer kept negative zero and the decoder ignored bytes after a complete Flate stream. 106 now
publish and none of the 321 files regressed. Of the 25 that stay rejected, 12 need a CMYK source
profile, 5 run scripts that set field colors or button icons, and the rest stop at a CMYK `/DA`, a
radio state outside its field value, a beveled widget border, the token limit, a non-device shading
space, an inline image without its end marker, a color that only a remapped default space could
show, or a page content stream that its pages need to edit differently. Every T1 and T2 comparison passed. Five files have T3 drift: the two
above, and three whose drift lies inside Highlight, Underline, or StrikeOut rectangles. Poppler and
PDFKit draw these markup annotations themselves by multiplying `/C` with the backdrop and ignore
the appearance stream, so on an inverted dark page their highlights turn dark; PDFium, MuPDF, and
PDF.js show the recolored appearance.

The 1,590 files that the full five-engine run had rejected for inversion were replayed through the
CLI on 2026-10-29 after the changes above: 675 now publish, 911 stay rejected, and 4 had failed
verification after planning. One was a verifier false positive: a push button whose `/MK /I` icon
is also drawn by its appearance stream compared the icon's recolored content instead of its
reference. Three had page streams that libqpdf recovers but the strict independent decoder rejects,
a Flate stream without its end or LZW data after the end code. The planner now decodes every page
and invoked stream with that decoder and rejects such files as `MALFORMED_INPUT`, even on
unselected pages, because verification models every page. The button file passes T1 and T2 in
PDFium and MuPDF. No file of the 675 changed its result.

A second pass on 2026-10-30 removed the largest remaining causes that were not policy:

- Type 3 fonts whose `/CharProcs` dictionary is indirect had no inventoried glyph streams, so
  native interpretation stopped with `PARSER_DISAGREEMENT` (56 files).
- The native scanner rejected inline stencils that state `/BPC 1`, which the specification allows
  and the independent parser already accepted; inline images may also carry the `/I`
  (Interpolate) rendering hint.
- A Form inside a colored pattern cell now takes the cell's initial color, not the page's.
- Shadings resolve indirect and inherited `/Resources` and indirect `/Shading` and `/Pattern`
  dictionaries.
- LZW streams may end with padding bits and an end-of-line after the end code, as Flate streams
  already could; the LZW file above now publishes.
- Xref offsets may point at whitespace before an object header (34 files).

Replaying all 4,495 full-tier files that reached the inversion check publishes 3,767 and rejects
728, with no verification or I/O failure. 877 of the 1,590 earlier rejections now publish. 15 of
the 2,905 files that published before are rejected because they hold a dynamic XFA form, a policy
that the form qualification above introduced. Three newly published files of each class pass T1
in PDFium and MuPDF at 72 DPI, and T2 wherever their images are recolored. The largest remaining
rejections are `MISSING_SOURCE_PROFILE` (232), `RESOURCE_LIMIT` (184), `UNSUPPORTED_SHADING` (77),
and `UNSUPPORTED_INLINE_IMAGE` (43, mostly CCITT data and named color spaces). Raising the
250,000-token page limit to 600,000 mostly turned `RESOURCE_LIMIT: content tokens` into the
512 MiB worker RSS limit (5 of 8 sampled files), so the limit stays.

A third pass on 2026-10-30 hardened the readers and removed further gaps. Every pypdf dictionary read
in the engine now names whether it resolves an indirect reference (`resolved_get`) or keeps it
(`unresolved_get`), and a test forbids the bare `dict.get` form that had hidden indirect
`/CharProcs` and shading resources. Both inline image parsers take their key, color space, filter,
and bit depth names from one native table, and a shared header list checks that they agree.
Inline stencil masks may appear in uncolored Type 3 glyphs, where they paint with the text color
(16 files); a shading used through a pattern may also be bound, unused, in a page or Form
`/Shading` dictionary, though not in AcroForm `/DR` (8 files); and filtered inline images may name
a color space resource, which keeps them preserved but not recolored (4 files). The replay of the
4,495 full-tier files now publishes 3,795 and rejects 700, with no verification failure and no
file that published before changing its result. The 28 newly published files pass T1, T2, and T3
in PDFium and MuPDF (`corpus-run --sha-file`).

Two measured limits remain. The standard `sRGB IEC61966-2.1` ICC profile differs from screen sRGB
by up to 0.002, twice the 0.001 screen tolerance, so ICCBased shadings are still not rewritten
exactly. Worker token limits stay at 250,000: the parent verifier already reached 440 MiB at about
283,000 tokens, because it parses each instruction independently, so raising the limit needs a
streaming verifier first.

A five-engine run of the 5,000 full-tier files on 2026-10-30 (first page, 144 DPI, PDFium 156.0.8076.0,
MuPDF 1.28.2, Poppler 26.10.0, PDF.js 6.4.299, PDFKit 1451.5.3) recorded 3,757 PASS, 1,152 REJECTED,
and 91 FAIL files; 3,795 inversions published and verified, matching the CLI replay, so the hard
512 MiB worker allocation budget turned no earlier publication into a rejection. Of 110 FAIL records,
95 are T3 drift between engines, 9 T1, and 6 T2; the other FAIL files have no original render in at
least one engine. Sixteen files fail that did not before, all of them newly published: thirteen only
drift between engines, and the three with T1 or T2 records reduce to renderer behavior already seen
or new to this run: PDFKit antialiasing one level off on a blended page, a CropBox of 14,402 points
over a 4-point MediaBox that Poppler, PDF.js, and PDFKit do not clip, and MuPDF knocking out the
backdrop under text filled with a shading pattern, which leaves the glyph area at the same partial
alpha in the original and the output.

Structure-level qualification (2026-10-30) revisited the 505 full-tier files rejected before
inversion. RC4 encryption (40- and 128-bit, and RC4 crypt filters), consistently renamed crypt
filters, and unencrypted metadata are qualified; signed and certified files are published after
their signed revision with a report warning; and readers tolerate only byte-checked benign xref
quirks: entry 0 written as generation 65536, a trailer /Size below the table's highest object,
objects freed for generation 0 in later revisions, PDF versions 1.8 to 2.9, a missing or
misspelled final %%EOF, inert text of up to 1 KiB after it, appearance states named by a name or
null, and direct annotations that draw nothing. An orphaned generation is accepted only when its
number lives in no other generation and every reference names it: one file whose page lived in two
generations rendered other annotations in MuPDF, which takes the newest definition, and is now
rejected. A CLI replay of all 5,000 files publishes 3,992 (197 more) with no verification failure
and no earlier publication changed; the newly published files pass T1, T2, and T3 in PDFium and
MuPDF. Longer tails stay rejected because qpdf looks for startxref only in the last kilobyte.

