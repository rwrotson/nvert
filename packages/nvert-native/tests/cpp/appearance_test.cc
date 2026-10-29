// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <cstddef>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <gtest/gtest.h>
#include <qpdf/QPDFObjectHandle.hh>

#include "nvert_native/interpret.h"
#include "tests/cpp/test_pdf.h"

namespace nvert_native {
namespace {

using ::nvert_native::testing::BlockerCodes;
using ::nvert_native::testing::DefaultLimits;
using ::nvert_native::testing::TestPdf;

using Codes = std::vector<std::string>;

// Builds one page whose annotations carry appearance streams.
class AnnotatedPdf {
 public:
  explicit AnnotatedPdf(const std::string& content = "")
      : page_(
            pdf_.AddPage({content}, pdf_.Parse("<< /Font << /F1 << /Type /Font "
                                               "/Subtype /Type1 >> >> >>"))),
        annotations_(QPDFObjectHandle::newArray()) {
    page_.replaceKey("/Annots", annotations_);
  }

  TestPdf& Pdf() { return pdf_; }

  QPDFObjectHandle Appearance(const std::string& content,
                              const std::string& dictionary = "<< >>") {
    QPDFObjectHandle stream = pdf_.Stream(content, dictionary);
    QPDFObjectHandle entries = stream.getDict();
    if (!entries.hasKey("/BBox")) {
      entries.replaceKey("/BBox", pdf_.Parse("[0 0 1 1]"));
    }
    return stream;
  }

  // Adds an annotation with /Rect [0 0 1 1] unless the dictionary sets one.
  QPDFObjectHandle Annotate(const QPDFObjectHandle& appearance,
                            const std::string& dictionary = "<< >>") {
    QPDFObjectHandle annotation = pdf_.Parse(dictionary);
    if (!annotation.hasKey("/Rect")) {
      annotation.replaceKey("/Rect", pdf_.Parse("[0 0 1 1]"));
    }
    annotation.replaceKey("/AP", appearance);
    annotations_.appendItem(annotation);
    return annotation;
  }

  PageInterpretation Interpret() { return pdf_.Interpret(); }

 private:
  TestPdf pdf_;
  QPDFObjectHandle page_;
  QPDFObjectHandle annotations_;
};

QPDFObjectHandle Entries(
    const std::vector<std::pair<std::string, QPDFObjectHandle>>& items) {
  QPDFObjectHandle dictionary = QPDFObjectHandle::newDictionary();
  for (const auto& [key, value] : items) dictionary.replaceKey(key, value);
  return dictionary;
}

TEST(AppearanceTest, RunsAppearancesInAnnotationAndEntryOrder) {
  AnnotatedPdf pdf("0 0 1 1 re f");
  const QPDFObjectHandle first = pdf.Appearance("0 0 1 1 re f");
  const QPDFObjectHandle off = pdf.Appearance("0 0 1 1 re S");
  const QPDFObjectHandle on = pdf.Appearance("");
  const QPDFObjectHandle second = pdf.Appearance("0 0 1 1 re f");
  pdf.Annotate(
      Entries({{"/D", Entries({{"/On", on},
                               {"/Off", off},
                               {"/Bad", QPDFObjectHandle::newNull()}})},
               {"/N", first}}));
  pdf.Annotate(QPDFObjectHandle::newInteger(1));
  pdf.Annotate(Entries({{"/N", second}, {"/R", QPDFObjectHandle::newNull()}}));

  const PageInterpretation page = pdf.Interpret();

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.invocations.size(), 5);
  const std::vector<std::pair<std::string, int>> expected = {
      {"/N", first.getObjectID()},
      {"/D /Off", off.getObjectID()},
      {"/D /On", on.getObjectID()},
      {"/N", second.getObjectID()}};
  std::size_t cursor = page.invocations[0].span_count;
  for (std::size_t index = 0; index < expected.size(); ++index) {
    const Invocation& invocation = page.invocations[index + 1];
    EXPECT_EQ(invocation.kind, "appearance");
    EXPECT_EQ(invocation.parent, 0);
    EXPECT_EQ(invocation.caller_span, -1);
    EXPECT_EQ(invocation.depth, 1);
    EXPECT_EQ(invocation.resource, expected[index].first);
    EXPECT_EQ(invocation.object_number, expected[index].second);
    EXPECT_EQ(invocation.first_span, cursor);
    cursor += invocation.span_count;
  }
  EXPECT_EQ(cursor, page.spans.size());
  ASSERT_EQ(page.paints.size(), 4);
  EXPECT_EQ(page.paints[1].invocation, 1);
  EXPECT_EQ(page.paints[2].invocation, 2);
  EXPECT_EQ(page.paints[3].invocation, 4);
}

TEST(AppearanceTest, StartsFromTheDefaultStateWithItsOwnResources) {
  AnnotatedPdf pdf("1 0 0 rg 1 w");
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f")}}));
  pdf.Annotate(Entries({{"/N", pdf.Appearance("BT /F1 9 Tf (a) Tj ET")}}));

  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].fill_source, -1);
  EXPECT_EQ(page.paints[1].fill_source, -1);
  EXPECT_EQ(BlockerCodes(page), Codes{"MISSING_RESOURCE"});
}

TEST(AppearanceTest, MapsTheTransformedBoundingBoxOntoTheRectangle) {
  AnnotatedPdf pdf;
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 2 re f",
                                              "<< /BBox [0 0 1 2] >>")}}),
               "<< /Rect [10 20 30 60] >>");
  pdf.Annotate(Entries({{"/N", pdf.Appearance(
                                   "0 0 2 1 re f",
                                   "<< /BBox [0 0 2 1] /Matrix [0 1 -1 0 0 0] "
                                   ">>")}}),
               "<< /Rect [10 20 30 60] >>");

  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.paints.size(), 2);
  for (const PaintUse& paint : page.paints) {
    ASSERT_TRUE(paint.has_bbox);
    EXPECT_DOUBLE_EQ(paint.bbox[0], 10);
    EXPECT_DOUBLE_EQ(paint.bbox[1], 20);
    EXPECT_DOUBLE_EQ(paint.bbox[2], 30);
    EXPECT_DOUBLE_EQ(paint.bbox[3], 60);
  }
}

TEST(AppearanceTest, UnreadableGeometryIsUnknown) {
  AnnotatedPdf pdf;
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f")}}),
               "<< /Rect [0 0 1] >>");
  pdf.Annotate(Entries(
      {{"/N", pdf.Appearance("0 0 1 1 re f", "<< /BBox [0 0 0 1] >>")}}));
  // A tiny box mapped onto a huge rectangle scales beyond a double.
  const std::string tiny = "0." + std::string(200, '0') + "1";
  const std::string huge = "1" + std::string(200, '0') + ".0";
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f",
                                              "<< /BBox [0 0 " + tiny + " " +
                                                  tiny + "] >>")}}),
               "<< /Rect [0 0 " + huge + " " + huge + "] >>");

  for (const char* dictionary :
       {"<< /BBox [0 0 1 0] >>", "<< /Matrix [1 0] >>", "<< /BBox 1 >>"}) {
    pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f", dictionary)}}));
  }

  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.paints.size(), 6);
  for (const PaintUse& paint : page.paints) EXPECT_FALSE(paint.has_bbox);
}

TEST(AppearanceTest, NeverRecordsTheBackgroundCandidate) {
  AnnotatedPdf pdf;
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f")}}),
               "<< /Rect [0 0 612 792] /OC << >> >>");

  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.background.kind, "none");
}

TEST(AppearanceTest, BlocksGroupsAndRecursion) {
  AnnotatedPdf pdf;
  pdf.Annotate(Entries(
      {{"/N", pdf.Appearance("", "<< /Group << /CS /DeviceCMYK >> >>")}}));
  QPDFObjectHandle recursive =
      pdf.Appearance("/Fm Do", "<< /Resources << /XObject << >> >> >>");
  recursive.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/Fm", recursive);
  recursive.getDict().replaceKey("/Subtype",
                                 QPDFObjectHandle::newName("/Form"));
  pdf.Annotate(Entries({{"/N", recursive}}));

  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(BlockerCodes(page),
            (Codes{"UNSUPPORTED_COLOR_SPACE", "INVALID_CONTENT"}));
  EXPECT_EQ(page.blockers[0].span, -1);
}

TEST(AppearanceTest, CapsRecordedGroupBlockers) {
  AnnotatedPdf pdf;
  for (std::size_t index = 0; index < kMaxRecordedBlockers + 1; ++index) {
    pdf.Annotate(Entries(
        {{"/N", pdf.Appearance("", "<< /Group << /CS /DeviceCMYK >> >>")}}));
  }

  InterpretLimits limits = DefaultLimits();
  limits.max_invocations = kMaxRecordedBlockers + 2;
  const PageInterpretation page = pdf.Pdf().Interpret(limits);

  EXPECT_EQ(page.blockers.size(), kMaxRecordedBlockers);
  EXPECT_EQ(page.blocker_count, kMaxRecordedBlockers + 1);
}

TEST(AppearanceTest, EnforcesInvocationAndTokenLimits) {
  AnnotatedPdf pdf("0 0 1 1 re f");
  pdf.Annotate(Entries({{"/N", pdf.Appearance("0 0 1 1 re f")}}));
  InterpretLimits limits = DefaultLimits();
  limits.max_invocations = 1;
  EXPECT_THROW(pdf.Pdf().Interpret(limits), std::runtime_error);
  limits = DefaultLimits();
  limits.max_tokens = pdf.Interpret().invocations[0].span_count;
  EXPECT_THROW(pdf.Pdf().Interpret(limits), std::runtime_error);
}

}  // namespace
}  // namespace nvert_native
