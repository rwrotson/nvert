// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_INTERPRET_H_
#define NVERT_NATIVE_INTERPRET_H_

#include <array>
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include <qpdf/QPDF.hh>

#include "nvert_native/scan.h"

namespace nvert_native {

// Bounds the decoded bytes, tokens, streams, stacks, and invocations of one
// page. Decoded bytes and tokens include every Form and glyph it executes.
struct InterpretLimits {
  std::size_t max_decoded_bytes;
  std::size_t max_tokens;
  std::size_t max_streams;
  std::size_t max_stack_depth;
  std::size_t max_operands;
  std::size_t max_form_depth;
  std::size_t max_invocations;
};

// An affine matrix [a b c d e f] that maps (x, y) to
// (a x + c y + e, b x + d y + f).
using Matrix = std::array<double, 6>;
// An axis-aligned box [x0 y0 x1 y1] with x0 <= x1 and y0 <= y1.
using Box = std::array<double, 4>;

inline constexpr Matrix kIdentity = {1, 0, 0, 1, 0, 0};

// A Form /BBox clip: the box in Form space and the matrix that maps Form
// space to default user space.
struct ClipBox {
  Matrix matrix;
  Box box;
};

// The graphics conditions of the first visible marking instruction of a
// page. The services layer decides from them whether it is a provable page
// background.
struct BackgroundCandidate {
  // "none" when the page marks nothing, "path_fill" for a fill-only path
  // outside glyph descriptions, and "other" otherwise.
  std::string kind = "none";
  // The PaintUse index of a path_fill, otherwise -1.
  std::int64_t paint = -1;
  // False when a cm, path, or Form matrix operand could not be read, or the
  // mark is inside a glyph description.
  bool geometry_known = false;
  Matrix ctm = kIdentity;
  // The path is exactly one re, whose x, y, width, and height are in rect.
  bool single_rect = false;
  std::array<double, 4> rect{};
  // The /BBox clips of the enclosing Forms, outermost first.
  std::vector<ClipBox> clips;
  // A clipping path or text clip is in effect.
  bool clipped = false;
  // Constant fill alpha below 1 or a soft mask is in effect.
  bool transparent = false;
  // The mark is inside optional content.
  bool optional = false;
  // An enclosing Form is a transparency group.
  bool grouped = false;
};

// One non-stencil image use. An inline image has object 0 0 and no resource.
struct ImagePlacement {
  std::size_t instruction;
  std::size_t operator_span;
  std::size_t invocation;
  int object_number;
  int generation;
  std::string resource;
  // The unit square under the CTM, valid when has_bbox is set.
  bool has_bbox;
  Box bbox;
  Matrix ctm;
  // No mask, soft mask, alpha, or graphics-state transparency applies.
  bool opaque;
  // The image has no clip, optional content, group, or non-normal blend.
  bool canvas_cover_eligible;
  bool transfer_function;
};

// One executed content stream: the page Contents (invocation 0), a Form
// XObject, a soft-mask group, or a Type 3 glyph description. A soft-mask
// group and everything it invokes are protected: they record spans only. Its
// spans are the contiguous range [first_span, first_span + span_count) of
// PageInterpretation::spans.
struct Invocation {
  std::string kind;
  // Index of the invoking invocation, or -1 for the page.
  std::int64_t parent;
  // The executed stream, or 0 0 for the page Contents.
  int object_number;
  int generation;
  // The XObject or glyph name that selected the stream.
  std::string resource;
  // The Do or text-show operator span in the parent, or -1 for the page.
  std::int64_t caller_span;
  std::size_t first_span;
  std::size_t span_count;
  std::size_t depth;
};

// One color-setting instruction. Span fields index PageInterpretation::spans.
struct ColorOp {
  std::size_t instruction;
  std::string target;
  std::string op;
  std::string family;
  std::string resource;
  std::vector<std::size_t> operand_spans;
  std::size_t first_span;
  std::size_t operator_span;
  // Index of the color op that selected the current color space, or -1 for
  // the initial DeviceGray space.
  std::int64_t space_source;
  std::size_t invocation;
  // The ICC profile stream of an ICCBased family, otherwise 0 0.
  int profile_object;
  int profile_generation;
};

// One painting instruction and the color ops that define its colors.
struct PaintUse {
  std::size_t instruction;
  std::string kind;
  // Text rendering mode for text paints, otherwise -1.
  int render_mode;
  // The rendering intent in effect: AbsoluteColorimetric, Perceptual,
  // Saturation, or RelativeColorimetric for the default and unknown names.
  std::string intent;
  // Overprint is enabled for the fill or stroke channel, by /op or /OP.
  bool fill_overprint;
  bool stroke_overprint;
  bool transfer_function;
  bool uses_fill;
  bool uses_stroke;
  // Index of the defining color op, -1 for the initial black, or -2 inside a
  // Type 3 glyph for the color of the text that shows it.
  std::int64_t fill_source;
  std::int64_t stroke_source;
  // First span of the path object for paths, otherwise of the instruction.
  std::size_t start_span;
  std::size_t operator_span;
  std::size_t invocation;
  // The bounds in default user space of the transformed path points or the
  // stencil unit square, valid when has_bbox is set. Curve control points are
  // included, so the bounds may exceed the painted area.
  bool has_bbox;
  Box bbox;
};

// A sufficient bound on a text show's extent across one page axis.
// An unknown axis cannot establish that the text leaves the page visible.
struct TextCoverage {
  std::size_t operator_span;
  std::size_t invocation;
  std::string axis;
  double extent;
};

// One direct shading or shading-pattern use in an interpreted invocation.
struct ShadingUse {
  std::size_t instruction;
  std::string kind;
  std::string resource;
  int shading_object;
  int shading_generation;
  int pattern_object;
  int pattern_generation;
  std::size_t operator_span;
  std::size_t invocation;
  std::string intent;
  bool overprint;
  bool transparent;
  bool transfer_function;
  bool protected_role;
  // Default user space bounds of the clip that a direct shading fills, valid
  // when has_bbox is set; an unbounded clip leaves the page fully covered.
  bool has_bbox;
  Box bbox;
};

// One ExtGState use that selects a non-normal blend mode with an inversion
// dual. Modes keep their PDF names, in /BM array order.
struct BlendUse {
  std::size_t instruction;
  std::string resource;
  // The ExtGState dictionary, or 0 0 when it is direct.
  int state_object;
  int state_generation;
  std::vector<std::string> modes;
  std::size_t operator_span;
  std::size_t invocation;
  bool protected_role;
};

// A feature that prevents transforming the page, with a stable code.
struct Blocker {
  std::string code;
  // Span index, or -1 for a page-level condition.
  std::int64_t span;
  std::string message;
};

// Lexical spans, invocations, color instructions, paint uses, and blockers of
// one page.
struct PageInterpretation {
  std::size_t page_index;
  std::vector<LexicalSpan> spans;
  std::vector<Invocation> invocations;
  std::vector<ColorOp> color_ops;
  std::vector<PaintUse> paints;
  std::vector<TextCoverage> text_coverage;
  std::vector<ShadingUse> shadings;
  std::vector<BlendUse> blends;
  // At most kMaxRecordedBlockers entries; blocker_count counts all of them.
  std::vector<Blocker> blockers;
  std::size_t blocker_count;
  std::size_t images_skipped;
  std::size_t graphics_state_uses;
  BackgroundCandidate background;
  std::vector<ImagePlacement> images;
};

inline constexpr std::size_t kMaxRecordedBlockers = 64;
// The PaintUse source of a glyph paint that uses the showing text's color.
inline constexpr std::int64_t kInheritedColor = -2;

// Interprets the given pages of one PDF. Throws std::runtime_error whose
// message starts with a rejection code for limits and malformed input.
std::vector<PageInterpretation> InterpretPages(
    QPDF& pdf, const std::vector<std::size_t>& page_indexes,
    const InterpretLimits& limits);

// Opens the PDF at path without recovery, then interprets the given pages.
std::vector<PageInterpretation> InterpretPages(
    const std::string& path, const std::vector<std::size_t>& page_indexes,
    const InterpretLimits& limits);

}  // namespace nvert_native

#endif  // NVERT_NATIVE_INTERPRET_H_
