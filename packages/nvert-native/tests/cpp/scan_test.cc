// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/scan.h"

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <exception>
#include <functional>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <gtest/gtest.h>
#include <qpdf/Pl_Flate.hh>
#include <qpdf/Pl_String.hh>
#include <qpdf/QPDFObjectHandle.hh>

#include "tests/cpp/test_pdf.h"

namespace nvert_native {
namespace {

using ::nvert_native::testing::TestPdf;

std::string ErrorMessage(const std::function<void()>& action) {
  try {
    action();
  } catch (const std::exception& error) {
    return error.what();
  }
  return "";
}

std::vector<LexicalSpan> ScanOne(const std::string& content,
                                 std::size_t max_tokens = 1000,
                                 bool* stopped = nullptr) {
  return ScanDecoded(content, {{4, 0, 0, content.size()}}, max_tokens, stopped);
}

std::string Compress(const std::string& samples) {
  std::string compressed;
  Pl_String sink("compressed", nullptr, compressed);
  Pl_Flate deflate("deflate", &sink, Pl_Flate::a_deflate);
  deflate.writeString(samples);
  deflate.finish();
  return compressed;
}

std::string JpegEnvelope() {
  return {'\xFF', '\xD8', '\xFF', '\xE0', '\x00', '\x06', '\xFF', '\xD9',
          'E',    'I',    '\xFF', '\xDA', '\x00', '\x02', '\x10', '\xFF',
          '\x00', '\x20', '\xFF', '\xD0', '\x30', '\xFF', '\xD9'};
}

std::string PackLzwCodes(const std::vector<int>& codes) {
  std::string output;
  std::uint32_t buffer = 0;
  int bits = 0;
  int width = 9;
  int next_code = 258;
  bool previous = false;
  for (const int code : codes) {
    buffer = (buffer << width) | static_cast<std::uint32_t>(code);
    bits += width;
    while (bits >= 8) {
      bits -= 8;
      output.push_back(static_cast<char>((buffer >> bits) & 255));
    }
    buffer &= (1U << bits) - 1;
    if (code == 256) {
      width = 9;
      next_code = 258;
      previous = false;
    } else if (code != 257) {
      if (previous && next_code <= 4095) {
        ++next_code;
        if (width < 12 && next_code == (1 << width) - 1) ++width;
      }
      previous = true;
    }
  }
  if (bits != 0) output.push_back(static_cast<char>(buffer << (8 - bits)));
  return output;
}

TEST(ScanTest, PreservesEveryByteAndTokenKind) {
  const std::string content =
      "% note\n/Name 1 -2.5 (str) <414> [ ] << >> true null { } op\r\n";

  const std::vector<LexicalSpan> spans = ScanOne(content);

  std::string joined;
  std::vector<std::string> kinds;
  for (const LexicalSpan& span : spans) {
    EXPECT_EQ(span.object_number, 4);
    EXPECT_EQ(span.offset, joined.size());
    joined += span.raw;
    if (span.kind != "space") kinds.push_back(span.kind);
  }
  EXPECT_EQ(joined, content);
  EXPECT_EQ(kinds,
            std::vector<std::string>(
                {"comment", "name", "integer", "real", "string", "string",
                 "array_open", "array_close", "dict_open", "dict_close", "bool",
                 "null", "brace_open", "brace_close", "word"}));
}

TEST(ScanTest, SplitsWhitespaceAcrossStreamsAndAssignsOwners) {
  const std::string decoded = "1 g  f";
  const std::vector<StreamSegment> segments = {{4, 0, 0, 4}, {5, 2, 4, 6}};

  const std::vector<LexicalSpan> spans = ScanDecoded(decoded, segments, 100);

  ASSERT_EQ(spans.size(), 6);
  EXPECT_EQ(spans[3].raw, " ");
  EXPECT_EQ(spans[3].object_number, 4);
  EXPECT_EQ(spans[4].raw, " ");
  EXPECT_EQ(spans[4].object_number, 5);
  EXPECT_EQ(spans[4].generation, 2);
  EXPECT_EQ(spans[4].offset, 0);
}

TEST(ScanTest, SkipsLeadingEmptyStreams) {
  const std::vector<LexicalSpan> spans =
      ScanDecoded("1 g", {{4, 0, 0, 0}, {5, 0, 0, 3}}, 100);

  ASSERT_EQ(spans.size(), 3);
  EXPECT_EQ(spans[0].object_number, 5);
}

TEST(ScanTest, TreatsStreamBoundariesAsTokenBoundaries) {
  const std::vector<LexicalSpan> spans =
      ScanDecoded("0.2 g0 0 m", {{4, 0, 0, 5}, {5, 0, 5, 10}}, 100);

  std::vector<std::string> tokens;
  for (const LexicalSpan& span : spans) {
    if (span.kind != "space") tokens.push_back(span.raw);
  }
  EXPECT_EQ(tokens, std::vector<std::string>({"0.2", "g", "0", "0", "m"}));
  EXPECT_EQ(spans[3].object_number, 5);
  EXPECT_EQ(spans[3].offset, 0);
}

TEST(ScanTest, RejectsMalformedAndOversizedInput) {
  EXPECT_EQ(ErrorMessage([] { ScanOne(")"); }),
            "MALFORMED_INPUT: invalid content token");
  EXPECT_EQ(ErrorMessage([] { ScanOne("(open", 100); }),
            "MALFORMED_INPUT: invalid content token");
  for (const std::vector<StreamSegment>& segments :
       std::vector<std::vector<StreamSegment>>{{},
                                               {{4, 0, 0, 1}},
                                               {{4, 0, 1, 3}},
                                               {{4, 0, 0, 2}, {5, 0, 1, 3}},
                                               {{4, 0, 0, 3}, {5, 0, 3, 2}}}) {
    EXPECT_EQ(ErrorMessage([&] { ScanDecoded("1 g", segments, 100); }),
              "MALFORMED_INPUT: content streams do not cover decoded bytes");
  }
  EXPECT_EQ(ErrorMessage([] { ScanOne("1 2 3", 2); }),
            "RESOURCE_LIMIT: content tokens");
}

TEST(ScanTest, ScansFixedLengthInlineImagesWithoutSearchingForEi) {
  const std::string content =
      "q BI /W 6 /H 1 /CS /G /BPC 8 ID a EI b EI 0.5 g Q";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::string joined;
  for (const LexicalSpan& span : spans) joined += span.raw;
  EXPECT_EQ(joined, content);
  const auto data = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(data, spans.end());
  EXPECT_EQ(data->raw, "a EI b");
  EXPECT_EQ((data + 2)->raw, "EI");
  EXPECT_EQ(spans.back().raw, "Q");
}

TEST(ScanTest, RejectsInlineImagesWithUnknownLengthsOrMissingEnd) {
  for (const std::string& content :
       {"BI /W 1 /H 1 /CS /G ID x EI",
        "BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID x EI",
        "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID 78 EI",
        "BI /W 1 /H 1 /CS /G /BPC 8 ID x EX"}) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(content);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
  }
}

TEST(ScanTest, ScansSelfTerminatingFilteredInlineImages) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID 784549> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /A85 ID Gb~> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID " +
      std::string(
          "\x03"
          "EI x"
          "\x80",
          6) +
      " EI 0.5 g";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({"784549>", "Gb~>",
                                            std::string("\x03"
                                                        "EI x"
                                                        "\x80",
                                                        6)}));
  EXPECT_EQ(spans.back().raw, "g");
}

TEST(ScanTest, PreservesWrappedBilevelInlineDataWithBoundedOuterFilter) {
  for (const std::string& filter : {"/CCF", "/JBIG2Decode"}) {
    const std::string content =
        "BI /W 1 /H 1 /CS /G /BPC 1 /F [/AHx " + filter + "] ID 00> EI 0.5 g";
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto data = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(data, spans.end());
    EXPECT_EQ(data->raw, "00>");
    EXPECT_EQ(spans.back().raw, "g");
    const std::string direct =
        "BI /W 1 /H 1 /CS /G /BPC 1 /F " + filter + " ID x EI";
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(direct);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
  }
}

TEST(ScanTest, AcceptsFullFilteredInlineNamesAndRunLengthRepeat) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /Filter /ASCIIHexDecode ID 78> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /ASCII85Decode ID Gb~> EI "
      "BI /W 3 /H 1 /CS /G /BPC 8 /F /RunLengthDecode ID " +
      std::string(
          "\xfe"
          "x"
          "\x80",
          3) +
      " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({"78>", "Gb~>",
                                            std::string("\xfe"
                                                        "x"
                                                        "\x80",
                                                        3)}));
}

TEST(ScanTest, ScansFlateInlineImageThroughCompressedEnd) {
  const std::string compressed = Compress("x");
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID " + compressed +
      " EI 0.5 g BI /W 1 /H 1 /CS /G /BPC 8 /Filter /FlateDecode ID " +
      compressed + " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({compressed, compressed}));
}

TEST(ScanTest, ScansLzwInlineImageAndChainedLzw) {
  const std::string compressed("\x80\x1e\x20\x20", 4);
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /LZW ID " + compressed +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /Filter /LZWDecode ID " + compressed +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /LZW] "
      "ID 801E2020> EI BI /W 1 /H 1 /CS /G /BPC 8 "
      "/F [/RL /LZWDecode] ID " +
      std::string("\x03\x80\x1e\x20\x20\x80", 6) + " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>(
                      {compressed, compressed, "801E2020>",
                       std::string("\x03\x80\x1e\x20\x20\x80", 6)}));
}

TEST(ScanTest, RejectsMalformedLzwInlineFraming) {
  const std::string header = "BI /W 1 /H 1 /CS /G /BPC 8 /F /LZW ID ";
  const std::vector<std::string> malformed = {
      std::string("\x80\x1e\x20", 3),
      std::string("\x80\x1e\x20\x21", 4),
      std::string("\x80\x80", 2),
  };
  for (const std::string& data : malformed) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(header + data + " EI");
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
  }
  EXPECT_TRUE(ErrorMessage([&] {
                ScanOne(header + std::string("\x80\x1e\x20", 3));
              }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
}

TEST(ScanTest, ScansLzwAcrossCodeWidthsAndRejectsClearLimit) {
  std::vector<int> codes(5000, 65);
  codes.insert(codes.begin(), 256);
  codes.push_back(257);
  const std::string encoded = PackLzwCodes(codes);
  const std::string header = "BI /W 5000 /H 1 /CS /G /BPC 8 /F /LZW ID ";
  const std::vector<LexicalSpan> spans = ScanOne(header + encoded + " EI");
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, encoded);

  std::vector<int> excessive(1025, 256);
  excessive.push_back(257);
  EXPECT_TRUE(ErrorMessage([&] {
                ScanOne(header + PackLzwCodes(excessive) + " EI");
              }).starts_with("UNSUPPORTED_INLINE_IMAGE: LZW clear limit"));
}

TEST(ScanTest, ScansQualifiedInlineFilterChains) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl] ID 4142> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /Filter [/ASCII85Decode /FlateDecode] "
      "ID Gb~> EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/RL /Fl] ID " +
      std::string(
          "\x02"
          "EI "
          "\x80",
          5) +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/ASCIIHexDecode /Fl] "
      "ID 78> EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/A85 /Fl] "
      "ID Gb~> EI BI /W 1 /H 1 /CS /G /BPC 8 "
      "/F [/RunLengthDecode /Fl] ID " +
      std::string(
          "\x00"
          "x"
          "\x80",
          3) +
      " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({"4142>", "Gb~>",
                                            std::string("\x02"
                                                        "EI "
                                                        "\x80",
                                                        5),
                                            "78>", "Gb~>",
                                            std::string("\x00"
                                                        "x"
                                                        "\x80",
                                                        3)}));
}

TEST(ScanTest, ScansSeveralPlainInlineFiltersBeforeCompression) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /A85] ID 78> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 "
      "/F [/ASCII85Decode /RunLengthDecode /FlateDecode] ID Gb~> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 "
      "/F [/RL /AHx /A85 /LZW] ID " +
      std::string(
          "\x02"
          "EI "
          "\x80",
          5) +
      " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({"78>", "Gb~>",
                                            std::string("\x02"
                                                        "EI "
                                                        "\x80",
                                                        5)}));
}

TEST(ScanTest, ScansEightInlineFilters) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 "
      "/F [/AHx /A85 /RL /AHx /A85 /RL /AHx /Fl] ID 78> EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, "78>");
}

TEST(ScanTest, ScansPackedGrayInlineRows) {
  const std::vector<std::pair<std::string, std::string>> cases = {
      {"1", std::string("\xA5\x4F", 2)},
      {"2", std::string("\x1B\xE4", 2)},
      {"4", std::string("\x12\x3F\xAB\xC7", 4)},
  };
  for (const auto& [bits, samples] : cases) {
    std::string content = "BI /W 3 /H 2 /CS /G /BPC ";
    content += bits;
    content += " ID ";
    content += samples;
    content += " EI";
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end());
    EXPECT_EQ(image->raw, samples);
  }
}

TEST(ScanTest, ScansFixedLengthInlineStencil) {
  const std::string content = "BI /W 3 /H 2 /IM true ID \xA5\x5F EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, "\xA5\x5F");
}

TEST(ScanTest, ScansInlineStencilsThatStateOneBit) {
  for (const std::string& content :
       {std::string("BI /W 3 /H 2 /IM true /BPC 1 ID \xA5\x5F EI"),
        std::string("BI /W 3 /H 2 /BPC 1 /IM true ID \xA5\x5F EI"),
        std::string("BI /W 3 /H 2 /IM true /I false ID \xA5\x5F EI")}) {
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end()) << content;
    EXPECT_EQ(image->raw, "\xA5\x5F");
  }
  for (const std::string& content :
       {std::string("BI /W 1 /H 1 /IM true /BPC 8 ID x EI"),
        std::string("BI /W 1 /H 1 /BPC 8 /IM true ID x EI"),
        std::string("BI /W 1 /H 1 /IM true /BPC 1 /BPC 1 ID x EI"),
        std::string("BI /W 1 /H 1 /CS /G /BPC 8 /I 1 ID x EI"),
        std::string(
            "BI /W 1 /H 1 /CS /G /BPC 8 /I true /Interpolate true ID x EI")}) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos)
        << content;
  }
}

TEST(ScanTest, ScansFilteredInlineImagesInNamedColorSpaces) {
  for (const std::string& content :
       {std::string("BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx ID 78> EI"),
        std::string("BI /W 1 /H 1 /ColorSpace /R1 /BPC 8 /F /AHx ID 78> EI")}) {
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end()) << content;
    EXPECT_EQ(image->raw, "78>");
  }
  for (const std::string& content : {
           std::string("BI /W 1 /H 1 /CS /R1 /BPC 8 ID x EI"),
           std::string(
               "BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx /D [1 0] ID 78> EI"),
           std::string(
               "BI /W 1 /H 1 /CS /R1 /BPC 8 /F /AHx /DP null ID 78> EI"),
           std::string("BI /W 1 /CS /R1 /BPC 8 /F /AHx ID 78> EI"),
           std::string("BI /H 1 /CS /R1 /BPC 8 /F /AHx ID 78> EI"),
           std::string("BI /W 1 /H 1 /CS /R1 /F /AHx ID 78> EI"),
           std::string("BI /W 8 /H 1 /CS /R1 /IM true /F /AHx ID 0f> EI"),
           std::string("BI /W 8 /H 1 /IM true /CS /R1 /F /AHx ID 0f> EI"),
           std::string("BI /W 1 /H 1 /CS /R1 /CS /G /BPC 8 /F /AHx ID 78> EI"),
           std::string("BI /W 1 /H 1 /CS /R1 /CS /R2 /BPC 8 /F /AHx ID 78> EI"),
           std::string("BI /W 1 /H 1 /CS /R1 /CS [/I /G 0 <00>] /BPC 8 /F /AHx "
                       "ID 78> EI"),
           std::string("BI /W 1 /H 1 /CS /Indexed /BPC 8 /F /AHx ID 78> EI"),
       }) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos)
        << content;
  }
}

TEST(ScanTest, ScansInlineDecodeArray) {
  const std::string content = "BI /W 1 /H 1 /CS /G /BPC 8 /D [1 0] ID x EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, "x");
}

TEST(ScanTest, ScansCmykInlineImageWithEightDecodeValues) {
  for (const std::string& space : {"/CMYK", "/DeviceCMYK"}) {
    const std::string content =
        "BI /W 1 /H 1 /CS " + space + " /BPC 8 /D [0 1 0 1 0 1 0 1] ID abcd EI";
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end());
    EXPECT_EQ(image->raw, "abcd");
  }
  for (const std::string& content : {
           "BI /W 1 /H 1 /CS /CMYK /BPC 4 ID ab EI",
           "BI /W 1 /H 1 /CS /CMYK /BPC 8 "
           "/D [0 1 0 1 0 1 0 1 0] ID abcd EI",
       }) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos);
  }
  for (const std::string& data : {
           std::string{},
           std::string{'\xFF', '\xD8', '\xFF'},
           std::string{'\xFF', '\xD8', '\xFF', '\xE0'},
       }) {
    const std::string content = "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + data;
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos);
  }
}

TEST(ScanTest, InlineColorSpaceLongNamesAndUnknownName) {
  EXPECT_NO_THROW(ScanOne("BI /W 1 /H 1 /CS /DeviceRGB /BPC 8 ID abc EI"));
  EXPECT_NO_THROW(ScanOne("BI /W 1 /H 1 /CS /DeviceCMYK /BPC 8 ID abcd EI"));
  EXPECT_TRUE(ErrorMessage([] {
                ScanOne("BI /W 1 /H 1 /CS /Unknown /BPC 8 ID x EI");
              }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
}

TEST(ScanTest, ScansIndexedInlineImageWithDirectLookup) {
  for (const std::string& content : {
           "BI /W 2 /H 1 /CS [/I /G 1 <00ff>] /BPC 1 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /DeviceRGB 0 (abc)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /DeviceCMYK 0 <01020304>] "
           "/BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /RGB 0 (abc)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /CMYK 0 <01020304>] "
           "/BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /DeviceGray 0 (x)] "
           "/BPC 8 ID x EI",
       }) {
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end());
    EXPECT_EQ(image->raw, "x");
  }
}

TEST(ScanTest, RejectsIndexedInlineHighValueOutsideByteRange) {
  EXPECT_TRUE(ErrorMessage([] {
                ScanOne(
                    "BI /W 1 /H 1 /CS [/Indexed /G 256 (x)] "
                    "/BPC 8 ID x EI");
              }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
  EXPECT_TRUE(ErrorMessage([] {
                ScanOne(
                    "BI /W 1 /H 1 /CS [/Indexed /G 1.5 (x)] "
                    "/BPC 8 ID x EI");
              }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
}

TEST(ScanTest, ScansDctInlineImageThroughJpegEndMarker) {
  const std::string jpeg = JpegEnvelope();
  for (const std::string& filter : {"/DCT", "/DCTDecode", "[/DCT]"}) {
    std::string content = "BI /W 1 /H 1 /CS /G /BPC 8 /F ";
    content.append(filter).append(" ID ").append(jpeg).append(" EI 0.2 g");
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end());
    EXPECT_EQ(image->raw, jpeg);
  }
  const std::string progressive{'\xFF', '\xD8', '\xFF', '\xDA', '\x00', '\x02',
                                '\x10', '\xFF', '\xC4', '\x00', '\x02', '\xFF',
                                '\xDA', '\x00', '\x02', '\x20', '\xFF', '\xD9'};
  const std::vector<LexicalSpan> spans =
      ScanOne("BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + progressive + " EI");
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, progressive);
}

TEST(ScanTest, ScansWrappedDctInlineImageAndColorTransform) {
  std::string with_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP << /ColorTransform 0 >> ID ";
  with_parameters.append(JpegEnvelope()).append(" EI");
  std::string with_transform_one =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP << /ColorTransform 1 >> ID ";
  with_transform_one.append(JpegEnvelope()).append(" EI");
  const std::string wrapped_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null << /ColorTransform 0 >>] ID ffd8ffda0002ffd9> EI";
  const std::string early_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 "
      "/DP [null << /ColorTransform 1 >>] /F [/AHx /DCT] "
      "ID ffd8ffda0002ffd9> EI";
  const std::string wrapped_hex =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "ID ffd8ffda0002ffd9> EI";
  const std::string wrapped_null_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null null] ID ffd8ffda0002ffd9> EI";
  const std::string sole_null_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT /DP null ID " + JpegEnvelope() +
      " EI";
  const std::string sole_empty_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT /DP << >> ID " + JpegEnvelope() +
      " EI";
  const std::string wrapped_empty_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null << >>] ID ffd8ffda0002ffd9> EI";
  const std::string wrapped_hex_run_length =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /RL /DCT] "
      "ID 07ffd8ffda0002ffd980> EI";
  const std::vector<std::string> contents = {
      wrapped_hex,
      wrapped_hex_run_length,
      with_parameters,
      with_transform_one,
      wrapped_parameters,
      early_parameters,
      wrapped_null_parameters,
      sole_null_parameters,
      sole_empty_parameters,
      wrapped_empty_parameters,
  };
  for (const std::string& content : contents) {
    const std::vector<LexicalSpan> spans = ScanOne(content);
    const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
      return span.kind == "inline_image";
    });
    ASSERT_NE(image, spans.end());
  }
}

TEST(ScanTest, RejectsMalformedDctInlineData) {
  const std::string jpeg = JpegEnvelope();
  std::string chain_parameters = "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] ";
  chain_parameters.append(
      "/DP << /ColorTransform 0 >> ID ffd8ffda0002ffd9> EI");
  std::string non_dct_parameters = "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ";
  non_dct_parameters.append("/DP << /ColorTransform 0 >> ID 78> EI");
  const std::string wrong_array_length =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [<< /ColorTransform 0 >>] ID ffd8ffda0002ffd9> EI";
  const std::string wrong_array_position =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [<< /ColorTransform 0 >> null] ID ffd8ffda0002ffd9> EI";
  const std::string sole_dct_array =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP [<< /ColorTransform 0 >>] ID " +
      jpeg + " EI";
  const std::string non_dct_array =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl] "
      "/DP [null << /ColorTransform 0 >>] ID 78> EI";
  const std::string too_many_nulls =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null null null null null null null null null] "
      "ID ffd8ffda0002ffd9> EI";
  const std::string duplicate_dict =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [<< /ColorTransform 0 >> << /ColorTransform 1 >>] "
      "ID ffd8ffda0002ffd9> EI";
  const std::string too_many_before_dict =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null null null null null null null null "
      "<< /ColorTransform 0 >>] ID ffd8ffda0002ffd9> EI";
  const std::string invalid_array_item =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] "
      "/DP [null 1] ID ffd8ffda0002ffd9> EI";
  const std::vector<std::string> invalid = {
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + jpeg.substr(0, 8) + " EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + jpeg.substr(0, 21) + " EI",
      "BI /W 1 /H 1 /CS /G /BPC 4 /F /DCT ID " + jpeg + " EI",
      "BI /W 1 /H 1 /CS [/I /G 0 (x)] /BPC 8 /F /DCT ID " + jpeg + " EI",
      "BI /W 1 /H 1 /IM true /F /DCT ID " + jpeg + " EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/Fl /DCT] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP << /ColorTransform 2 >> ID " +
          jpeg + " EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP << /Predictor 1 >> ID " +
          jpeg + " EI",
      chain_parameters,
      std::string("BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] ") +
          "/DP null ID ffd8ffda0002ffd9> EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /DP null ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT "
      "/DP << /ColorTransform 0 /Predictor 1 >> ID " +
          jpeg + " EI",
      non_dct_parameters,
      wrong_array_length,
      wrong_array_position,
      sole_dct_array,
      non_dct_array,
      too_many_nulls,
      duplicate_dict,
      too_many_before_dict,
      invalid_array_item,
  };
  for (const std::string& content : invalid) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos)
        << content;
  }
  const std::vector<std::string> malformed = {
      std::string{'\xFF'},
      std::string{'\xFF', '\x00'},
      std::string{'\xFF', '\xD8', '\xFF', '\x00'},
      std::string{'\xFF', '\xD8', '\xFF', '\xD8'},
      std::string{'\xFF', '\xD8', '\xFF', '\xD9'},
      std::string{'\xFF', '\xD8', '\xFF', '\xD0'},
      std::string{'\xFF', '\xD8', '\xFF', '\x01'},
      std::string{'\xFF', '\xD8', '\xFF', '\xE0', '\x00'},
      std::string{'\xFF', '\xD8', '\xFF', '\xE0', '\x00', '\x01'},
      std::string{'\xFF', '\xD8', '\xFF', '\xE0', '\x00', '\x08', '\x10'},
      std::string{'\xFF', '\xD8', '\xFF', '\xFF'},
      std::string{'\xFF', '\xD8', '\xFF', '\xFF', '\xE0', '\x00', '\x02'},
  };
  for (const std::string& data : malformed) {
    const std::string content =
        "BI /W 1 /H 1 /CS /G /BPC 8 /F /DCT ID " + data + " EI";
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos);
  }
}

TEST(ScanTest, RejectsMalformedIndexedInlineColorSpace) {
  for (const std::string& content : {
           "BI /W 1 /H 1 /CS [/Indexed /G 1 <00>] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /Lab 0 (x)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /G 256 (x)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /G 0 (x) /G] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed 1 0 (x)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /G -1 (x)] /BPC 8 ID x EI",
           "BI /W 1 /H 1 /CS [/Indexed /G 0 1] /BPC 8 ID x EI",
           "BI /CS [/Indexed /G 0 (x)] /CS [] ID x EI",
           "BI /W 1 /H 1 /CS [/DeviceGray /G 0 (x)] /BPC 8 ID x EI",
       }) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos);
  }
}

TEST(ScanTest, ScansExplicitFalseInlineImageMask) {
  const std::vector<LexicalSpan> spans =
      ScanOne("BI /W 1 /H 1 /IM false /CS /G /BPC 8 ID x EI");
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, "x");
}

TEST(ScanTest, RejectsMalformedInlineMasksAndDecodeArrays) {
  const std::vector<std::string> invalid = {
      "BI /W 1 /H 1 /IM /G ID x EI",
      "BI /W 1 /H 1 /IM false /ImageMask false /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 1 /IM true ID x EI",
      "BI /W 1 /H 1 /CS /G /IM true ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /D [1 0] /Decode [0 1] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /D [true 0] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /D [1 0 1 0 1 0 1] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /D [1] ID x EI",
  };
  for (const std::string& content : invalid) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos)
        << content;
  }
  EXPECT_NO_THROW(ScanOne("BI /W 1 /H 1 /CS /G /BPC 8 /D [1.0 0.0] ID x EI"));
}

TEST(ScanTest, ScansInlineDecodeParameters) {
  std::string content = "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /DP << ";
  content.append("/Predictor 1 /Columns 1 /Colors 1 ");
  content.append("/BitsPerComponent 8 /EarlyChange 1 >> ID 78> EI");
  const std::vector<LexicalSpan> spans = ScanOne(content);
  const auto image = std::ranges::find_if(spans, [](const LexicalSpan& span) {
    return span.kind == "inline_image";
  });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, "78>");
}

TEST(ScanTest, RejectsMalformedInlineDecodeParameters) {
  std::string duplicate =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /DP << /Predictor 1 ";
  duplicate.append("/Predictor 1 >> ID 78> EI");
  std::string repeated =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /DP << /Predictor 1 >> ";
  repeated.append("/DecodeParms << /Columns 1 >> ID 78> EI");
  const std::vector<std::string> invalid = {
      "BI /W 1 /H 1 /CS /G /BPC 8 /DP << /Predictor 1 >> ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /DP << /Unknown 1 >> ID 78> EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /DP << /Predictor true >> ID 78> EI",
      duplicate,
      repeated,
  };
  for (const std::string& content : invalid) {
    EXPECT_NE(ErrorMessage([&content] {
                ScanOne(content);
              }).find("UNSUPPORTED_INLINE_IMAGE"),
              std::string::npos)
        << content;
  }
}

TEST(ScanTest, ScansAlignedLosslessInlineDecodeParameterArrays) {
  const std::string compressed = Compress("x");
  const std::string wrapped =
      std::string(1, static_cast<char>(compressed.size() - 1)) + compressed +
      "\x80";
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/RL /Fl] "
      "/DP [null << /Predictor 1 >>] ID " +
      wrapped + " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  const auto image = std::ranges::find_if(
      spans, [](const auto& span) { return span.kind == "inline_image"; });
  ASSERT_NE(image, spans.end());
  EXPECT_EQ(image->raw, wrapped);
  const std::string null_parameters =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/RL /Fl] /DP [null null] ID " + wrapped +
      " EI";
  EXPECT_NO_THROW(ScanOne(null_parameters));
}

TEST(ScanTest, RejectsMisalignedLosslessInlineDecodeParameterArrays) {
  const std::string compressed = Compress("x");
  const std::string wrapped =
      std::string(1, static_cast<char>(compressed.size() - 1)) + compressed +
      "\x80";
  const std::string header = "BI /W 1 /H 1 /CS /G /BPC 8 /F [/RL /Fl] /DP ";
  for (const std::string& parameters :
       {"[<< /Predictor 1 >> null]", "[null << /Predictor 1 >> null]"}) {
    std::string content = header;
    content += parameters;
    content += " ID ";
    content += wrapped;
    content += " EI";
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(content);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"))
        << parameters;
  }
  const std::string plain_final =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/RL /AHx] "
      "/DP [null << /Predictor 1 >>] ID x EI";
  EXPECT_TRUE(ErrorMessage([&] {
                ScanOne(plain_final);
              }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
}

TEST(ScanTest, ScansSingleNameInlineFilterArrays) {
  const std::string flate = Compress("x");
  const std::string lzw("\x80\x1e\x20\x20", 4);
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx] ID 78> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/Fl] ID " +
      flate + " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/LZW] ID " + lzw +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/ASCIIHexDecode] ID 78> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/ASCII85Decode] ID Gb~> EI "
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/RunLengthDecode] ID " +
      std::string(
          "\x00"
          "x"
          "\x80",
          3) +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/FlateDecode] ID " + flate +
      " EI BI /W 1 /H 1 /CS /G /BPC 8 /F [/LZWDecode] ID " + lzw + " EI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> data;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") data.push_back(span.raw);
  }
  EXPECT_EQ(data, std::vector<std::string>({"78>", flate, lzw, "78>", "Gb~>",
                                            std::string("\x00"
                                                        "x"
                                                        "\x80",
                                                        3),
                                            flate, lzw}));
}

TEST(ScanTest, RejectsOtherInlineFilterChains) {
  const std::vector<std::string> contents = {
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/Fl /AHx] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /DCT] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/DCT] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl /A85] ID x EI",
      std::string("BI /W 1 /H 1 /CS /G /BPC 8 ") +
          "/F [/AHx /A85 /RL /AHx /A85 /RL /AHx /RL /Fl] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl /Fl] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [1 /Fl] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx 1] ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/AHx /Fl] /F [/AHx /Fl] ID x EI",
  };
  for (const std::string& content : contents) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(content);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"))
        << content;
  }
}

TEST(ScanTest, RejectsInvalidFlateInlineData) {
  const std::string header = "BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID ";
  const std::string compressed = Compress("x");
  const std::vector<std::string> malformed = {
      "bad", compressed.substr(0, compressed.size() - 1),
      Compress(std::string((4 * 1024 * 1024) + 1, 'x'))};
  for (const std::string& data : malformed) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(header + data + " EI");
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"));
  }
}

TEST(ScanTest, RejectsMalformedFilteredInlineHeadersAndData) {
  const std::vector<std::string> contents = {
      "BI /W 1 /H 1 /CS /G /BPC 8 /F 1 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx /F /AHx ID 78> EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /Foo 1 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /A85 ID Gb EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID " + std::string("\x02"
                                                            "x",
                                                            2),
      "BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID " + std::string("\x00"
                                                            "x",
                                                            2),
  };
  for (const std::string& content : contents) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(content);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"))
        << content;
  }
}

TEST(ScanTest, ScansMultipleInlineImagesInOneStream) {
  const std::string content =
      "BI /W 1 /H 1 /CS /G /BPC 8 ID x EI "
      "BI /W 1 /H 1 /CS /RGB /BPC 8 ID abc EI Q";

  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> samples;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") samples.push_back(span.raw);
  }
  EXPECT_EQ(samples, std::vector<std::string>({"x", "abc"}));

  const std::string binary =
      std::string("BI /W 1 /H 1 /CS /G /BPC 8 ID\t") + '\0' + " EI";
  const std::vector<LexicalSpan> binary_spans = ScanOne(binary);
  EXPECT_EQ(binary_spans[binary_spans.size() - 3].raw, std::string(1, '\0'));
}

TEST(ScanTest, RejectsInvalidFixedLengthInlineImageHeaders) {
  const std::vector<std::string> contents = {
      "BI",
      "BI /W",
      "BI 1 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8",
      "BI /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G ID x EI",
      "BI /W 0 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W -1 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W /Bad /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /W 1 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 0 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H /Bad /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS 1 /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /CMYK /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC /Bad ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 3 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 IDx EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 ID",
      "BI /W 100 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 100 /CS /G /BPC 8 ID x EI",
      "BI /W 4 /H 1 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 4 /CS /G /BPC 8 ID x EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 ID xEI",
      "BI /W 1 /H 1 /CS /G /BPC 8 ID x /Bad",
  };
  for (const std::string& content : contents) {
    EXPECT_TRUE(ErrorMessage([&] {
                  ScanOne(content);
                }).starts_with("UNSUPPORTED_INLINE_IMAGE:"))
        << content;
  }
}

TEST(ScanTest, AcceptsFullNamesAndPdfWhitespaceInInlineImages) {
  const std::string content =
      std::string(
          "BI /Width 1 /Height 1 /ColorSpace /DeviceGray "
          "/BitsPerComponent 8 ID") +
      '\0' + "x\rEI BI /W 1 /H 1 /CS /RGB /BPC 8 ID\nabc\fEI";
  const std::vector<LexicalSpan> spans = ScanOne(content);
  std::vector<std::string> samples;
  for (const LexicalSpan& span : spans) {
    if (span.kind == "inline_image") samples.push_back(span.raw);
  }
  EXPECT_EQ(samples, std::vector<std::string>({"x", "abc"}));
}

TEST(ScanTest, LimitsInlineImageDataSpans) {
  const std::string content = "BI /W 1 /H 1 /CS /G /BPC 8 ID x EI";
  const std::size_t total = ScanOne(content).size();

  EXPECT_EQ(ErrorMessage([&] { ScanOne(content, total - 2); }),
            "RESOURCE_LIMIT: content tokens");
}

TEST(ScanTest, InlineImagesStopOnlyWhenRequested) {
  bool stopped = true;
  const std::vector<LexicalSpan> plain = ScanOne("1 g", 100, &stopped);
  EXPECT_FALSE(stopped);
  EXPECT_EQ(plain.size(), 3);

  const std::vector<LexicalSpan> spans =
      ScanOne("q BI /W 1 ID x EI Q", 100, &stopped);
  EXPECT_TRUE(stopped);
  EXPECT_EQ(spans.back().raw, "BI");
}

TEST(ScanTest, DecodesFlateStreamsWithinLimits) {
  TestPdf pdf;
  std::string compressed;
  Pl_String sink("compressed", nullptr, compressed);
  Pl_Flate deflate("deflate", &sink, Pl_Flate::a_deflate);
  deflate.writeString("0 0 m 1 1 l S");
  deflate.finish();
  QPDFObjectHandle stream = pdf.Stream("", "<< >>");
  stream.replaceStreamData(compressed,
                           QPDFObjectHandle::newName("/FlateDecode"),
                           QPDFObjectHandle::newNull());

  EXPECT_EQ(DecodeStream(stream, 100), "0 0 m 1 1 l S");
  EXPECT_EQ(ErrorMessage([&] { DecodeStream(stream, 4); }),
            "RESOURCE_LIMIT: decoded stream bytes");
  EXPECT_THROW(DecodeStream(QPDFObjectHandle::newInteger(1), 100),
               std::invalid_argument);
}

TEST(ScanTest, LimitsUnfilteredStreams) {
  TestPdf pdf;
  const QPDFObjectHandle stream = pdf.Stream("0 0 m 1 1 l S");

  EXPECT_EQ(ErrorMessage([&] { DecodeStream(stream, 4); }),
            "RESOURCE_LIMIT: decoded stream bytes");
}

TEST(ScanTest, RejectsUndecodableStreams) {
  TestPdf pdf;
  QPDFObjectHandle stream = pdf.Stream("data", "<< >>");
  stream.replaceStreamData("data", QPDFObjectHandle::newName("/JBIG2Decode"),
                           QPDFObjectHandle::newNull());

  EXPECT_EQ(ErrorMessage([&] { DecodeStream(stream, 100); }),
            "UNSUPPORTED_FILTER: content stream decode failed");

  QPDFObjectHandle damaged = pdf.Stream("data", "<< >>");
  damaged.replaceStreamData("data", QPDFObjectHandle::newName("/FlateDecode"),
                            QPDFObjectHandle::newNull());
  EXPECT_EQ(ErrorMessage([&] { DecodeStream(damaged, 100); }),
            "MALFORMED_INPUT: content stream decode failed");
}

TEST(ScanTest, DecodesOrderedPageContents) {
  TestPdf pdf;
  const QPDFObjectHandle single = pdf.AddPage({"1 g"});
  QPDFObjectHandle array = pdf.AddPage({"1 g", "", " f"});
  const QPDFObjectHandle absent = pdf.AddPage({});

  const DecodedPage one = DecodePageContents(single, 100, 8);
  EXPECT_EQ(one.decoded, "1 g");
  ASSERT_EQ(one.segments.size(), 1);

  const DecodedPage many = DecodePageContents(array, 100, 8);
  EXPECT_EQ(many.decoded, "1 g f");
  ASSERT_EQ(many.segments.size(), 3);
  EXPECT_EQ(many.segments[1].start, many.segments[1].end);
  EXPECT_EQ(many.segments[2].start, 3);

  EXPECT_TRUE(DecodePageContents(absent, 100, 8).segments.empty());
  EXPECT_EQ(ErrorMessage([&] { DecodePageContents(array, 100, 2); }),
            "RESOURCE_LIMIT: page content streams");
  EXPECT_EQ(ErrorMessage([&] { DecodePageContents(array, 4, 8); }),
            "RESOURCE_LIMIT: decoded stream bytes");
}

TEST(ScanTest, RejectsDirectPageContents) {
  TestPdf pdf;
  QPDFObjectHandle page = pdf.AddPage({});
  page.replaceKey("/Contents", QPDFObjectHandle::newInteger(1));

  EXPECT_EQ(ErrorMessage([&] { DecodePageContents(page, 100, 8); }),
            "MALFORMED_INPUT: page content is not an indirect stream");
  page.replaceKey("/Contents", pdf.Pdf().makeIndirectObject(
                                   QPDFObjectHandle::newDictionary()));
  EXPECT_EQ(ErrorMessage([&] { DecodePageContents(page, 100, 8); }),
            "MALFORMED_INPUT: page content is not an indirect stream");
}

}  // namespace
}  // namespace nvert_native
