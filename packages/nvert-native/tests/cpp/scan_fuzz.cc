// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include "nvert_native/scan.h"

namespace {

constexpr std::size_t kMaxTokens = 4096;

// Every span must lie inside the input and repeat its bytes exactly.
bool SpansAreExact(const std::string& decoded,
                   const std::vector<nvert_native::LexicalSpan>& spans) {
  return std::ranges::all_of(
      spans, [&decoded](const nvert_native::LexicalSpan& span) {
        return span.offset <= decoded.size() &&
               span.length <= decoded.size() - span.offset &&
               span.raw == decoded.substr(span.offset, span.length) &&
               span.object_number == 4 && span.generation == 0;
      });
}

}  // namespace

extern "C" int LLVMFuzzerTestOneInput(const std::uint8_t* data,
                                      std::size_t size) {
  const std::string decoded(reinterpret_cast<const char*>(data), size);
  try {
    const std::vector<nvert_native::LexicalSpan> spans =
        nvert_native::ScanDecoded(decoded, {{4, 0, 0, decoded.size()}},
                                  kMaxTokens);
    if (!SpansAreExact(decoded, spans)) {
      __builtin_trap();
    }
  } catch (const std::runtime_error& error) {
    // Rejections are expected and carry a stable code; crashes, sanitizer
    // reports, and other exceptions are failures.
    if (std::string_view(error.what()).find(": ") == std::string_view::npos) {
      __builtin_trap();
    }
  }
  return 0;
}
