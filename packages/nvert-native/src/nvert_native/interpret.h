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

// Bounds the decoded bytes, tokens, streams, and stacks of one page.
struct InterpretLimits {
  std::size_t max_decoded_bytes;
  std::size_t max_tokens;
  std::size_t max_streams;
  std::size_t max_stack_depth;
  std::size_t max_operands;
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
};

// One painting instruction and the color ops that define its colors.
struct PaintUse {
  std::size_t instruction;
  std::string kind;
  // Text rendering mode for text paints, otherwise -1.
  int render_mode;
  bool uses_fill;
  bool uses_stroke;
  // Index of the defining color op, or -1 for the initial black.
  std::int64_t fill_source;
  std::int64_t stroke_source;
  // First span of the path object for paths, otherwise of the instruction.
  std::size_t start_span;
  std::size_t operator_span;
};

// A feature that prevents transforming the page, with a stable code.
struct Blocker {
  std::string code;
  // Span index, or -1 for a page-level condition.
  std::int64_t span;
  std::string message;
};

// Lexical spans, color instructions, paint uses, and blockers of one page.
struct PageInterpretation {
  std::size_t page_index;
  std::vector<LexicalSpan> spans;
  std::vector<ColorOp> color_ops;
  std::vector<PaintUse> paints;
  // At most kMaxRecordedBlockers entries; blocker_count counts all of them.
  std::vector<Blocker> blockers;
  std::size_t blocker_count;
  std::size_t images_skipped;
  std::size_t graphics_state_uses;
};

inline constexpr std::size_t kMaxRecordedBlockers = 64;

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
