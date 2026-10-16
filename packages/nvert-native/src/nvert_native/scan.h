// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_SCAN_H_
#define NVERT_NATIVE_SCAN_H_

#include <cstddef>
#include <string>
#include <vector>

#include <qpdf/QPDFObjectHandle.hh>

namespace nvert_native {

// One lexical token piece with its owning stream and decoded byte offset.
struct LexicalSpan {
  int object_number;
  int generation;
  std::size_t offset;
  std::size_t length;
  std::string kind;
  std::string raw;
};

// The decoded byte range that one content stream occupies in a page sequence.
struct StreamSegment {
  int object_number;
  int generation;
  std::size_t start;
  std::size_t end;
};

// Decoded page contents with the ownership of each byte range.
struct DecodedPage {
  std::string decoded;
  std::vector<StreamSegment> segments;
};

// Decodes one stream within a byte limit. Throws std::runtime_error whose
// message starts with a rejection code.
std::string DecodeStream(QPDFObjectHandle object,
                         std::size_t max_decoded_bytes);

// Decodes the ordered page Contents streams as one logical sequence.
DecodedPage DecodePageContents(const QPDFObjectHandle& page,
                               std::size_t max_decoded_bytes,
                               std::size_t max_streams);

// Tokenizes decoded content. A non-null stop flag ends the scan after an
// inline image's BI operator instead of rejecting it, because inline image
// data needs a separate scanner.
std::vector<LexicalSpan> ScanDecoded(const std::string& decoded,
                                     const std::vector<StreamSegment>& segments,
                                     std::size_t max_tokens,
                                     bool* stopped_at_inline_image = nullptr);

}  // namespace nvert_native

#endif  // NVERT_NATIVE_SCAN_H_
