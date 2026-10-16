// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/scan.h"

#include <cstddef>
#include <exception>
#include <functional>
#include <stdexcept>
#include <string>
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

TEST(ScanTest, InlineImagesStopOnlyWhenRequested) {
  EXPECT_EQ(ErrorMessage([] { ScanOne("BI /W 1 ID x EI"); }),
            "UNSUPPORTED_INLINE_IMAGE: lexical scan");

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
