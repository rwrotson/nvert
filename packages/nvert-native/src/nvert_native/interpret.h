// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_INTERPRET_H_
#define NVERT_NATIVE_INTERPRET_H_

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

// One executed content stream: the page Contents (invocation 0), a Form
// XObject, or a Type 3 glyph description. Its spans are the contiguous range
// [first_span, first_span + span_count) of PageInterpretation::spans.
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

// An indirect object identity.
struct ObjectId {
  int object_number;
  int generation;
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
};

// One painting instruction and the color ops that define its colors.
struct PaintUse {
  std::size_t instruction;
  std::string kind;
  // Text rendering mode for text paints, otherwise -1.
  int render_mode;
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
  // At most kMaxRecordedBlockers entries; blocker_count counts all of them.
  std::vector<Blocker> blockers;
  std::size_t blocker_count;
  std::size_t images_skipped;
  std::size_t graphics_state_uses;
  // Soft-mask group Forms selected by ExtGState; their paints define coverage
  // and are never visible paint.
  std::vector<ObjectId> mask_forms;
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
