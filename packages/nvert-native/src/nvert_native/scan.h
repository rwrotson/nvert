// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_SCAN_H_
#define NVERT_NATIVE_SCAN_H_

#include <array>
#include <cstddef>
#include <string>
#include <string_view>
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

// An inline image header name and its abbreviation (ISO 32000-2, Tables 91
// and 92). The Python inline parser reads these tables through the binding,
// so both parsers accept the same keys, color spaces, filters, and depths.
struct InlineName {
  std::string_view abbreviation;
  std::string_view name;
  int channels;  // Color spaces only; 0 elsewhere and for Indexed.
};

inline constexpr std::array<InlineName, 9> kInlineKeys = {{
    {.abbreviation = "/W", .name = "/Width", .channels = 0},
    {.abbreviation = "/H", .name = "/Height", .channels = 0},
    {.abbreviation = "/BPC", .name = "/BitsPerComponent", .channels = 0},
    {.abbreviation = "/CS", .name = "/ColorSpace", .channels = 0},
    {.abbreviation = "/IM", .name = "/ImageMask", .channels = 0},
    {.abbreviation = "/F", .name = "/Filter", .channels = 0},
    {.abbreviation = "/D", .name = "/Decode", .channels = 0},
    {.abbreviation = "/DP", .name = "/DecodeParms", .channels = 0},
    {.abbreviation = "/I", .name = "/Interpolate", .channels = 0},
}};

inline constexpr std::array<InlineName, 4> kInlineColorSpaces = {{
    {.abbreviation = "/G", .name = "/DeviceGray", .channels = 1},
    {.abbreviation = "/RGB", .name = "/DeviceRGB", .channels = 3},
    {.abbreviation = "/CMYK", .name = "/DeviceCMYK", .channels = 4},
    {.abbreviation = "/I", .name = "/Indexed", .channels = 0},
}};

inline constexpr std::array<InlineName, 8> kInlineFilters = {{
    {.abbreviation = "/AHx", .name = "/ASCIIHexDecode", .channels = 0},
    {.abbreviation = "/A85", .name = "/ASCII85Decode", .channels = 0},
    {.abbreviation = "/RL", .name = "/RunLengthDecode", .channels = 0},
    {.abbreviation = "/Fl", .name = "/FlateDecode", .channels = 0},
    {.abbreviation = "/LZW", .name = "/LZWDecode", .channels = 0},
    {.abbreviation = "/DCT", .name = "/DCTDecode", .channels = 0},
    {.abbreviation = "/CCF", .name = "/CCITTFaxDecode", .channels = 0},
    {.abbreviation = "/JBIG2Decode", .name = "/JBIG2Decode", .channels = 0},
}};

inline constexpr std::array<int, 4> kInlineBitDepths = {1, 2, 4, 8};

// Returns the full name for a name or abbreviation in a table, or an empty
// view when the table does not contain it.
template <std::size_t N>
constexpr std::string_view InlineFullName(
    const std::array<InlineName, N>& table, std::string_view value) {
  for (const InlineName& entry : table) {
    if (value == entry.abbreviation || value == entry.name) return entry.name;
  }
  return {};
}

// Decodes one stream within a byte limit. Throws std::runtime_error whose
// message starts with a rejection code.
std::string DecodeStream(QPDFObjectHandle object,
                         std::size_t max_decoded_bytes);

// Decodes the ordered page Contents streams as one logical sequence.
DecodedPage DecodePageContents(const QPDFObjectHandle& page,
                               std::size_t max_decoded_bytes,
                               std::size_t max_streams);

// Tokenizes decoded content, including fixed-length unfiltered inline images.
// A non-null stop flag ends the scan after an inline image's BI operator.
std::vector<LexicalSpan> ScanDecoded(const std::string& decoded,
                                     const std::vector<StreamSegment>& segments,
                                     std::size_t max_tokens,
                                     bool* stopped_at_inline_image = nullptr);

}  // namespace nvert_native

#endif  // NVERT_NATIVE_SCAN_H_
