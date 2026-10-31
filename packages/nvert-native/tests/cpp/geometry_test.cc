// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <cstddef>
#include <numbers>
#include <string>
#include <utility>

#include <gtest/gtest.h>
#include <qpdf/QPDFObjectHandle.hh>

#include "nvert_native/interpret.h"
#include "tests/cpp/test_pdf.h"

namespace nvert_native {
namespace {

using ::nvert_native::testing::TestPdf;

std::string FontResources() {
  return "<< /Font << /F1 << /Subtype /TrueType >> >> >>";
}

PageInterpretation Interpret(const std::string& content,
                             const std::string& resources = "<< >>") {
  TestPdf pdf;
  pdf.AddPage({content}, pdf.Parse(resources));
  return pdf.Interpret();
}

// A page whose resources name one Form or image XObject.
PageInterpretation InterpretXObject(const std::string& content,
                                    const std::string& data,
                                    const std::string& dictionary,
                                    const std::string& extra = "") {
  TestPdf pdf;
  const QPDFObjectHandle xobject = pdf.Stream(data, dictionary);
  QPDFObjectHandle resources = pdf.Parse("<< " + extra + " >>");
  QPDFObjectHandle names = QPDFObjectHandle::newDictionary();
  names.replaceKey("/X", xobject);
  resources.replaceKey("/XObject", names);
  pdf.AddPage({content}, resources);
  return pdf.Interpret();
}

PageInterpretation InterpretForm(const std::string& content,
                                 const std::string& form,
                                 const std::string& dictionary) {
  return InterpretXObject(content, form,
                          "<< /Subtype /Form " + dictionary + " >>");
}

PageInterpretation InterpretImage(const std::string& content,
                                  const std::string& dictionary,
                                  const std::string& extra = "") {
  return InterpretXObject(content, "\xff",
                          "<< /Subtype /Image /Width 1 /Height 1 "
                          "/BitsPerComponent 8 /ColorSpace /DeviceGray " +
                              dictionary + " >>",
                          extra);
}

// A real with 301 integer digits, finite but large enough to overflow.
std::string Huge() { return "1" + std::string(300, '0') + ".0"; }

TEST(GeometryTest, PageWithoutMarksHasNoCandidate) {
  const PageInterpretation page = Interpret("q 1 0 0 1 5 5 cm Q");

  EXPECT_EQ(page.background.kind, "none");
  EXPECT_EQ(page.background.paint, -1);
  EXPECT_FALSE(page.background.geometry_known);
  EXPECT_TRUE(page.images.empty());
}

TEST(GeometryTest, FirstRectangleFillIsTheCandidate) {
  const PageInterpretation page =
      Interpret("1 g 0 0 100 100 re f 0 g 10 10 5 5 re f");

  const BackgroundCandidate& candidate = page.background;
  EXPECT_EQ(candidate.kind, "path_fill");
  EXPECT_EQ(candidate.paint, 0);
  EXPECT_TRUE(candidate.geometry_known);
  EXPECT_EQ(candidate.ctm, kIdentity);
  EXPECT_TRUE(candidate.single_rect);
  EXPECT_EQ(candidate.rect, (Box{0, 0, 100, 100}));
  EXPECT_TRUE(candidate.clips.empty());
  EXPECT_FALSE(candidate.clipped);
  EXPECT_FALSE(candidate.transparent);
  EXPECT_FALSE(candidate.optional);
  EXPECT_FALSE(candidate.grouped);
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_TRUE(page.paints[1].has_bbox);
  EXPECT_EQ(page.paints[1].bbox, (Box{10, 10, 15, 15}));
}

TEST(GeometryTest, TextCoverageUsesFontBoxAndTextTransform) {
  const std::string font =
      "<< /Font << /F1 << /Subtype /Type1 /BaseFont /Helvetica >> >> >>";
  const PageInterpretation page = Interpret(
      "BT /F1 12 Tf (A) Tj 0 1 -1 0 0 0 Tm (A) Tj "
      "1 1 0 1 0 0 Tm (A) Tj ET",
      font);

  ASSERT_EQ(page.text_coverage.size(), 3);
  EXPECT_EQ(page.text_coverage[0].axis, "y");
  EXPECT_DOUBLE_EQ(page.text_coverage[0].extent, 48);
  EXPECT_EQ(page.text_coverage[1].axis, "x");
  EXPECT_DOUBLE_EQ(page.text_coverage[1].extent, 48);
  EXPECT_EQ(page.text_coverage[2].axis, "unknown");
}

TEST(GeometryTest, TextCoverageReadsDescriptorsAndCidOrientation) {
  const std::string descriptor =
      "<< /Font << /F1 << /Subtype /Type1 /FontDescriptor "
      "<< /FontBBox [0 -200 1000 800] >> >> "
      "/F2 << /Subtype /Type0 /Encoding /Identity-H "
      "/DescendantFonts [<< /FontDescriptor "
      "<< /FontBBox [0 -200 1000 800] >> >>] >> "
      "/F3 << /Subtype /Type0 /Encoding /Identity-V "
      "/DescendantFonts [<< /FontDescriptor "
      "<< /FontBBox [0 -200 1000 800] >> >>] >> >> >>";
  const PageInterpretation page = Interpret(
      "BT /F1 12 Tf (A) Tj /F2 12 Tf <0041> Tj "
      "/F3 12 Tf <0041> Tj ET",
      descriptor);

  ASSERT_EQ(page.text_coverage.size(), 3);
  EXPECT_EQ(page.text_coverage[0].axis, "y");
  EXPECT_DOUBLE_EQ(page.text_coverage[0].extent, 12);
  EXPECT_EQ(page.text_coverage[1].axis, "y");
  EXPECT_EQ(page.text_coverage[2].axis, "unknown");
}

TEST(GeometryTest, InvalidCidAndType3MetricsHaveUnknownCoverage) {
  for (const std::string& font : {
           std::string("/Subtype /Type0 /Encoding 1 /DescendantFonts [<< >>]"),
           std::string(
               "/Subtype /Type0 /Encoding /Identity-H /DescendantFonts 1"),
           std::string(
               "/Subtype /Type0 /Encoding /Identity-H /DescendantFonts []"),
           std::string("/Subtype /Type0 /DescendantFonts [<< >>]"),
       }) {
    const PageInterpretation page = Interpret(
        "BT /F1 12 Tf (A) Tj ET", "<< /Font << /F1 << " + font + " >> >> >>");
    ASSERT_EQ(page.text_coverage.size(), 1);
    EXPECT_EQ(page.text_coverage[0].axis, "unknown");
  }
  TestPdf pdf;
  const QPDFObjectHandle font = pdf.Parse(
      "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] "
      "/CharProcs << >> /Encoding << /Differences [65 /A] >> >>");
  font.getKey("/CharProcs")
      .replaceKey("/A", pdf.Stream("1 0 d0 0 g 0 0 1 1 re f"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Font << >> >>");
  resources.getKey("/Font").replaceKey("/F1", font);
  pdf.AddPage({"BT /F1 12 Tf (A) Tj ET"}, resources);
  const PageInterpretation page = pdf.Interpret();
  ASSERT_EQ(page.text_coverage.size(), 1);
  EXPECT_EQ(page.text_coverage[0].axis, "unknown");
}

TEST(GeometryTest, Type3PaintMustFitDeclaredFontBox) {
  for (const auto& [glyph_content, expected_axis] :
       {std::pair{"1 0 d0 0 g 0 0 1 1 re f", "y"},
        std::pair{"1 0 d0 0 g 0 0 100 100 re f", "unknown"},
        std::pair{"1 0 d0 0 g 0 -1 1 1 re f", "unknown"},
        std::pair{"1 0 d0 0 g 0 0 1 100 re f", "unknown"},
        std::pair{"1 0 d0 100 w 0 0 m 1 1 l S", "unknown"},
        std::pair{"1 0 d0 f", "unknown"},
        std::pair{"1 0 d0 0 0 1 1 re f 0 0 1 1 re f", "y"},
        std::pair{"1 0 d0 0 0 1 1 re f 0 0 100 100 re f", "unknown"}}) {
    TestPdf pdf;
    const QPDFObjectHandle font = pdf.Parse(
        "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] "
        "/FontMatrix [1 0 0 1 0 0] /CharProcs << >> "
        "/Encoding << /Differences [65 /A] >> >>");
    font.getKey("/CharProcs").replaceKey("/A", pdf.Stream(glyph_content));
    const QPDFObjectHandle resources = pdf.Parse("<< /Font << >> >>");
    resources.getKey("/Font").replaceKey("/F1", font);
    pdf.AddPage({"BT /F1 1 Tf (A) Tj ET"}, resources);
    const PageInterpretation page = pdf.Interpret();
    ASSERT_EQ(page.text_coverage.size(), 1);
    EXPECT_EQ(page.text_coverage[0].axis, expected_axis);
  }
}

TEST(GeometryTest, EmptyType3GlyphHasNoCoverage) {
  TestPdf pdf;
  const QPDFObjectHandle font = pdf.Parse(
      "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] "
      "/FontMatrix [1 0 0 1 0 0] /CharProcs << >> "
      "/Encoding << /Differences [65 /A] >> >>");
  font.getKey("/CharProcs").replaceKey("/A", pdf.Stream("1 0 d0"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Font << >> >>");
  resources.getKey("/Font").replaceKey("/F1", font);
  pdf.AddPage({"BT /F1 100 Tf (A) Tj ET"}, resources);

  EXPECT_TRUE(pdf.Interpret().text_coverage.empty());
}

TEST(GeometryTest, Type3ImageMustFitDeclaredFontBox) {
  TestPdf pdf;
  const QPDFObjectHandle font = pdf.Parse(
      "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] "
      "/FontMatrix [1 0 0 1 0 0] /CharProcs << >> "
      "/Encoding << /Differences [65 /A] >> /Resources << /XObject << >> >> "
      ">>");
  const QPDFObjectHandle image =
      pdf.Stream("\xff",
                 "<< /Subtype /Image /Width 1 /Height 1 "
                 "/BitsPerComponent 8 /ColorSpace /DeviceGray >>");
  font.getKey("/Resources").getKey("/XObject").replaceKey("/Im", image);
  font.getKey("/CharProcs")
      .replaceKey("/A", pdf.Stream("1 0 d0 100 0 0 100 0 0 cm /Im Do"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Font << >> >>");
  resources.getKey("/Font").replaceKey("/F1", font);
  pdf.AddPage({"BT /F1 1 Tf (A) Tj ET"}, resources);
  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.text_coverage.size(), 1);
  EXPECT_EQ(page.text_coverage[0].axis, "unknown");
}

TEST(GeometryTest, MalformedTextStateAndStrokeWidthLoseTheirProof) {
  const PageInterpretation page = Interpret(
      "BT /F1 12 Tf 1 2 Tm (A) Tj 1 0 0 1 0 0 Tm "
      "0 Tz (A) Tj /Bad Tz (A) Tj ET 0 w 0 0 m 10 0 l S "
      "-1 w 0 0 m 10 0 l S 0 M 0 0 m 10 0 l S",
      "<< /Font << /F1 << /Subtype /Type1 /BaseFont /Helvetica >> >> >>");

  ASSERT_EQ(page.text_coverage.size(), 3);
  EXPECT_EQ(page.text_coverage[0].axis, "unknown");
  EXPECT_EQ(page.text_coverage[1].axis, "unknown");
  EXPECT_EQ(page.text_coverage[2].axis, "unknown");
  ASSERT_EQ(page.paints.size(), 6);
  EXPECT_FALSE(page.paints[3].has_bbox);
  EXPECT_FALSE(page.paints[4].has_bbox);
  EXPECT_FALSE(page.paints[5].has_bbox);
  const PageInterpretation malformed = Interpret("/Bad w 0 0 m 10 0 l S");
  ASSERT_EQ(malformed.paints.size(), 1);
  EXPECT_FALSE(malformed.paints[0].has_bbox);
}

TEST(GeometryTest, StrokeBoundsIncludeWidthAndMiterLimit) {
  const PageInterpretation page =
      Interpret("2 w 1 M 0 50 m 100 50 l S 100 w 0 50 m 100 50 l S");

  ASSERT_EQ(page.paints.size(), 2);
  const double corner = std::numbers::sqrt2;
  const Box first_bounds = {-corner, 50 - corner, 100 + corner, 50 + corner};
  EXPECT_EQ(page.paints[0].bbox, first_bounds);
  const double wide_radius = 50 * corner;
  const Box wide_bounds = {-wide_radius, 50 - wide_radius, 100 + wide_radius,
                           50 + wide_radius};
  EXPECT_EQ(page.paints[1].bbox, wide_bounds);
}

TEST(GeometryTest, GraphicsStateSetsStrokeGeometry) {
  const PageInterpretation page =
      Interpret("/Wide gs 0 50 m 100 50 l S /Bad gs 0 50 m 100 50 l S",
                "<< /ExtGState << /Wide << /LW 100 /ML 1 >> "
                "/Bad << /LW /Invalid >> >> >>");

  ASSERT_EQ(page.paints.size(), 2);
  const double radius = 50 * std::numbers::sqrt2;
  const Box wide_bounds = {-radius, 50 - radius, 100 + radius, 50 + radius};
  EXPECT_EQ(page.paints[0].bbox, wide_bounds);
  EXPECT_FALSE(page.paints[1].has_bbox);
}

TEST(GeometryTest, StrokedTextHasUnknownCoverage) {
  const PageInterpretation page = Interpret(
      "BT /F1 12 Tf 1 Tr (A) Tj 0 Tr (A) Tj ET",
      "<< /Font << /F1 << /Subtype /Type1 /BaseFont /Helvetica >> >> >>");

  ASSERT_EQ(page.text_coverage.size(), 2);
  EXPECT_EQ(page.text_coverage[0].axis, "unknown");
  EXPECT_EQ(page.text_coverage[1].axis, "y");
}

TEST(GeometryTest, EmptyTextShowsDoNotPaintOrClip) {
  const PageInterpretation page = Interpret(
      "BT /F1 100 Tf 4 Tr () Tj [] TJ [() 100 ()] TJ ET "
      "1 g 0 0 100 100 re f",
      "<< /Font << /F1 << /Subtype /Type1 /BaseFont /Helvetica >> >> >>");

  EXPECT_TRUE(page.text_coverage.empty());
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.background.kind, "path_fill");
  EXPECT_FALSE(page.background.clipped);
}

TEST(GeometryTest, TransformsComposeAndRestore) {
  const PageInterpretation page = Interpret(
      "q 2 0 0 2 10 20 cm 0 1 -1 0 0 0 cm 0 0 5 -5 re f Q 0 0 1 1 re f");

  EXPECT_EQ(page.background.ctm, (Matrix{0, 2, -2, 0, 10, 20}));
  EXPECT_EQ(page.background.rect, (Box{0, 0, 5, -5}));
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].bbox, (Box{10, 20, 20, 30}));
  EXPECT_EQ(page.paints[1].bbox, (Box{0, 0, 1, 1}));
}

TEST(GeometryTest, UnreadableTransformsMakeGeometryUnknown) {
  for (const std::string& transform :
       {std::string("1 0 0 1 cm"), std::string("1 0 0 1 0 /A cm"),
        Huge() + " 0 0 1 0 0 cm " + Huge() + " 0 0 1 0 0 cm"}) {
    const PageInterpretation page = Interpret(transform + " 0 0 1 1 re f");

    EXPECT_FALSE(page.background.geometry_known) << transform;
    EXPECT_FALSE(page.background.single_rect) << transform;
    EXPECT_FALSE(page.paints.at(0).has_bbox) << transform;
  }
}

TEST(GeometryTest, LongIntegerOperandsAreReadAsReals) {
  const std::string large = "1" + std::string(60, '0');
  const PageInterpretation page =
      Interpret(large + " 0 0 1 0 0 cm 0 0 1 1 re f");

  EXPECT_TRUE(page.background.geometry_known);
  EXPECT_DOUBLE_EQ(page.background.ctm[0], 1e60);
}

TEST(GeometryTest, PathBoundsIncludeEveryPoint) {
  const PageInterpretation page =
      Interpret("0 0 m 10 0 l 20 30 -5 2 4 4 c 7 8 9 9 v 1 2 -1 -2 y h f");

  EXPECT_EQ(page.background.kind, "path_fill");
  EXPECT_FALSE(page.background.single_rect);
  EXPECT_TRUE(page.background.geometry_known);
  EXPECT_EQ(page.paints.at(0).bbox, (Box{-5, -2, 20, 30}));
}

TEST(GeometryTest, InvalidPathOperandsDropBounds) {
  for (const std::string& path :
       {std::string("0 m 1 1 l"), std::string("0 0 m 1 c"),
        std::string("0 0 m 1 v"), std::string("0 0 1 re"),
        "0 0 1" + std::string(400, '0') + ".0 1 re"}) {
    const PageInterpretation page = Interpret(path + " f");

    EXPECT_EQ(page.background.kind, "path_fill") << path;
    EXPECT_FALSE(page.background.geometry_known) << path;
    EXPECT_FALSE(page.paints.at(0).has_bbox) << path;
  }
}

TEST(GeometryTest, OverflowingBoundsAreDropped) {
  const PageInterpretation page =
      Interpret(Huge() + " 0 0 1 0 0 cm 0 0 " + Huge() + " 1 re f");

  EXPECT_FALSE(page.paints.at(0).has_bbox);
  // The operands stay finite; the services layer rejects the overflow.
  EXPECT_TRUE(page.background.single_rect);
}

TEST(GeometryTest, ShapeFlagsDistinguishSingleRectangles) {
  EXPECT_FALSE(Interpret("0 0 1 1 re 2 2 1 1 re f").background.single_rect);
  EXPECT_FALSE(Interpret("0 0 1 1 re h f").background.single_rect);
  EXPECT_EQ(Interpret("0 0 1 1 re B").background.kind, "other");
  EXPECT_EQ(Interpret("0 0 1 1 re S").background.kind, "other");
}

TEST(GeometryTest, PaintWithoutPathHasNoBounds) {
  const PageInterpretation page = Interpret("0 0 1 1 re f f");

  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_TRUE(page.paints[0].has_bbox);
  EXPECT_FALSE(page.paints[1].has_bbox);
  EXPECT_FALSE(Interpret("f").background.geometry_known);
}

TEST(GeometryTest, ClippingTakesEffectAfterThePaint) {
  EXPECT_FALSE(Interpret("0 0 9 9 re W f").background.clipped);
  EXPECT_TRUE(Interpret("0 0 9 9 re W* n 0 0 9 9 re f").background.clipped);
  EXPECT_FALSE(Interpret("q 0 0 9 9 re W n Q 0 0 9 9 re f").background.clipped);
  EXPECT_FALSE(Interpret("0 0 9 9 re n 0 0 9 9 re f").background.clipped);
}

TEST(GeometryTest, ClippingTextModesClipAfterTheTextObject) {
  const PageInterpretation clipped =
      Interpret("BT /F1 1 Tf 7 Tr (a) Tj ET 0 0 9 9 re f", FontResources());
  EXPECT_EQ(clipped.background.kind, "path_fill");
  EXPECT_TRUE(clipped.background.clipped);

  const PageInterpretation visible =
      Interpret("BT /F1 1 Tf 3 Tr (a) Tj ET 0 0 9 9 re f", FontResources());
  EXPECT_FALSE(visible.background.clipped);

  const PageInterpretation filled =
      Interpret("BT /F1 1 Tf (a) Tj ET 0 0 9 9 re f", FontResources());
  EXPECT_EQ(filled.background.kind, "other");
}

TEST(GeometryTest, GraphicsStatesSetTransparency) {
  const auto candidate = [](const std::string& state) {
    return Interpret("/S gs 0 0 9 9 re f",
                     "<< /ExtGState << /S " + state + " >> >>")
        .background;
  };
  EXPECT_TRUE(candidate("<< /ca 0.5 >>").transparent);
  EXPECT_TRUE(candidate("<< /ca /Half >>").transparent);
  EXPECT_FALSE(candidate("<< /ca 1 /CA 0.2 >>").transparent);
  EXPECT_FALSE(candidate("<< /SMask /None >>").transparent);
  EXPECT_TRUE(candidate("<< /SMask << /S /Luminosity >> >>").transparent);
  EXPECT_FALSE(candidate("<< /LW 2 >>").transparent);
  EXPECT_TRUE(candidate("<< /BM /Multiply >>").transparent);
  EXPECT_TRUE(candidate("<< /BM [/Normal /Screen] >>").transparent);
  EXPECT_FALSE(candidate("<< /BM [/Normal /Compatible] >>").transparent);
  EXPECT_FALSE(Interpret("/M gs /N gs 0 0 9 9 re f",
                         "<< /ExtGState << /M << /BM /Multiply >> "
                         "/N << /BM /Normal >> >> >>")
                   .background.transparent);
  EXPECT_FALSE(Interpret("q /S gs Q 0 0 9 9 re f",
                         "<< /ExtGState << /S << /ca 0 >> >> >>")
                   .background.transparent);
}

TEST(GeometryTest, OptionalContentMarksTheCandidate) {
  EXPECT_TRUE(Interpret("/OC /L BDC 0 0 9 9 re f EMC").background.optional);
  EXPECT_FALSE(Interpret("/Span BMC 0 0 9 9 re f EMC").background.optional);
  EXPECT_FALSE(
      Interpret("/Span << >> BDC 0 0 9 9 re f EMC").background.optional);
  EXPECT_FALSE(Interpret("BDC 0 0 9 9 re f").background.optional);
  EXPECT_FALSE(
      Interpret("/OC /L BDC EMC EMC 0 0 9 9 re f").background.optional);
}

TEST(GeometryTest, FormsComposeMatricesAndClipToTheirBoxes) {
  const PageInterpretation page =
      InterpretForm("q 1 0 0 1 10 20 cm /X Do Q", "0 0 50 50 re f",
                    "/Matrix [2 0 0 2 1 1] /BBox [60 60 0 0]");

  const BackgroundCandidate& candidate = page.background;
  EXPECT_EQ(candidate.kind, "path_fill");
  EXPECT_TRUE(candidate.geometry_known);
  EXPECT_EQ(candidate.ctm, (Matrix{2, 0, 0, 2, 11, 21}));
  ASSERT_EQ(candidate.clips.size(), 1);
  EXPECT_EQ(candidate.clips[0].matrix, candidate.ctm);
  EXPECT_EQ(candidate.clips[0].box, (Box{0, 0, 60, 60}));
  EXPECT_FALSE(candidate.grouped);
  EXPECT_FALSE(candidate.optional);
  EXPECT_EQ(page.paints.at(0).bbox, (Box{11, 21, 111, 121}));
}

TEST(GeometryTest, FormMembershipAndUnreadableGeometry) {
  EXPECT_TRUE(InterpretForm("/X Do", "0 0 9 9 re f",
                            "/BBox [0 0 9 9] /Group << /S /Transparency >>")
                  .background.grouped);
  EXPECT_TRUE(InterpretForm("/X Do", "0 0 9 9 re f",
                            "/BBox [0 0 9 9] /OC << /Type /OCG >>")
                  .background.optional);
  EXPECT_TRUE(
      InterpretForm("/OC /L BDC /X Do EMC", "0 0 9 9 re f", "/BBox [0 0 9 9]")
          .background.optional);
  for (const std::string& dictionary :
       {std::string("/Matrix [1 0 0 1] /BBox [0 0 9 9]"),
        std::string("/Matrix [1 0 0 1 0 /A] /BBox [0 0 9 9]"),
        std::string("/Matrix 3 /BBox [0 0 9 9]"), std::string(""),
        std::string("/BBox [0 0 9 /A]"),
        "/Matrix [" + Huge() + " 0 0 1 0 0] /BBox [0 0 9 9]"}) {
    const PageInterpretation page = InterpretForm(
        Huge() + " 0 0 1 0 0 cm /X Do", "0 0 9 9 re f", dictionary);
    EXPECT_FALSE(page.background.geometry_known) << dictionary;
    EXPECT_TRUE(page.background.clips.empty()) << dictionary;
  }
}

TEST(GeometryTest, ImagesRecordPlacementAndOpacity) {
  const PageInterpretation page =
      InterpretImage("q 100 0 0 50 5 6 cm /X Do Q 0 0 9 9 re f", "");

  ASSERT_EQ(page.images.size(), 1);
  const ImagePlacement& image = page.images[0];
  EXPECT_TRUE(image.has_bbox);
  EXPECT_EQ(image.bbox, (Box{5, 6, 105, 56}));
  EXPECT_EQ(image.ctm, (Matrix{100, 0, 0, 50, 5, 6}));
  EXPECT_TRUE(image.opaque);
  EXPECT_TRUE(image.canvas_cover_eligible);
  EXPECT_GT(image.object_number, 0);
  EXPECT_EQ(image.generation, 0);
  EXPECT_EQ(image.resource, "/X");
  EXPECT_EQ(image.invocation, 0);
  EXPECT_EQ(image.instruction, 2);
  EXPECT_LT(image.instruction, page.paints.at(0).instruction);
  EXPECT_EQ(page.background.kind, "other");
  EXPECT_EQ(page.background.paint, -1);
  EXPECT_FALSE(page.background.single_rect);
}

TEST(GeometryTest, ClippedAndOptionalImagesCannotProveHiddenCanvas) {
  EXPECT_FALSE(InterpretImage("0 0 1 1 re W n /X Do", "")
                   .images.at(0)
                   .canvas_cover_eligible);
  EXPECT_FALSE(InterpretImage("/OC /L BDC /X Do EMC", "")
                   .images.at(0)
                   .canvas_cover_eligible);
  EXPECT_FALSE(InterpretImage("/S gs /X Do", "",
                              "/ExtGState << /S << /BM /Multiply >> >>")
                   .images.at(0)
                   .canvas_cover_eligible);
}

TEST(GeometryTest, InlineImagesUseCanvasCoverageEligibility) {
  const std::string image = "BI /W 1 /H 1 /CS /G /BPC 8 ID x EI";
  EXPECT_TRUE(Interpret(image).images.at(0).canvas_cover_eligible);
  EXPECT_FALSE(
      Interpret("0 0 1 1 re W n " + image).images.at(0).canvas_cover_eligible);
  EXPECT_FALSE(InterpretForm("/X Do", image, "/BBox [0 0 1 1]")
                   .images.at(0)
                   .canvas_cover_eligible);
  EXPECT_FALSE(InterpretForm("/X Do", image, "/Group << /S /Transparency >>")
                   .images.at(0)
                   .canvas_cover_eligible);
}

TEST(GeometryTest, MasksAndAlphaMakeImagesTranslucent) {
  const auto opaque = [](const std::string& dictionary,
                         const std::string& content = "/X Do",
                         const std::string& extra = "") {
    return InterpretImage(content, dictionary, extra).images.at(0).opaque;
  };
  EXPECT_FALSE(opaque("/SMask 1 0 R"));
  EXPECT_FALSE(opaque("/Mask [0 0]"));
  EXPECT_FALSE(opaque("/SMaskInData 1"));
  EXPECT_FALSE(opaque("/SMaskInData /Yes"));
  EXPECT_TRUE(opaque("/SMaskInData 0"));
  EXPECT_FALSE(opaque("", "/S gs /X Do", "/ExtGState << /S << /ca 0.5 >> >>"));
  EXPECT_FALSE(opaque("", "/S gs /X Do",
                      "/ExtGState << /S << /SMask << /S /Alpha >> >> >>"));
}

TEST(GeometryTest, ImagesWithUnknownOrOverflowingGeometryHaveNoBounds) {
  const PageInterpretation unknown = InterpretImage("1 cm /X Do", "");
  EXPECT_FALSE(unknown.images.at(0).has_bbox);
  EXPECT_FALSE(unknown.background.geometry_known);

  const std::string wide = "17" + std::string(307, '0') + ".0";
  const PageInterpretation overflow =
      InterpretImage(wide + " 0 " + wide + " 1 0 0 cm /X Do", "");
  EXPECT_FALSE(overflow.images.at(0).has_bbox);
}

TEST(GeometryTest, StencilMasksAreBoundedPaints) {
  const PageInterpretation page = InterpretXObject(
      "q 10 0 0 20 1 2 cm /X Do Q", "\xff",
      "<< /Subtype /Image /Width 1 /Height 1 /ImageMask true >>");

  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "stencil_mask");
  EXPECT_TRUE(page.paints[0].has_bbox);
  EXPECT_EQ(page.paints[0].bbox, (Box{1, 2, 11, 22}));
  EXPECT_EQ(page.background.kind, "other");
  EXPECT_TRUE(page.images.empty());
}

TEST(GeometryTest, GlyphMarksHaveLocalGeometry) {
  TestPdf pdf;
  const QPDFObjectHandle font = pdf.Parse(
      "<< /Type /Font /Subtype /Type3 /CharProcs << >> "
      "/Encoding << /Differences [97 /a] >> "
      "/FontBBox [0 0 1 1] /FontMatrix [1 0 0 1 0 0] >>");
  font.getKey("/CharProcs")
      .replaceKey("/a", pdf.Stream("1 0 d0 1 0 0 rg 0 0 1 1 re f"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Font << >> >>");
  resources.getKey("/Font").replaceKey("/T", font);
  pdf.AddPage({"BT /T 1 Tf (a) Tj ET 0 0 9 9 re f"}, resources);
  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(page.background.kind, "other");
  EXPECT_FALSE(page.background.geometry_known);
  EXPECT_TRUE(page.paints.at(0).has_bbox);
  EXPECT_EQ(page.paints.at(0).bbox, (Box{0, 0, 1, 1}));
  ASSERT_EQ(page.text_coverage.size(), 1);
  EXPECT_EQ(page.text_coverage[0].axis, "y");
}

// A page with one indirect shading /S and, optionally, a Form /X that uses it.
PageInterpretation InterpretShading(const std::string& content,
                                    const std::string& form = "",
                                    const std::string& dictionary = "") {
  TestPdf pdf;
  const QPDFObjectHandle shading = pdf.Pdf().makeIndirectObject(
      pdf.Parse("<< /ShadingType 2 /ColorSpace /DeviceRGB "
                "/Coords [0 0 10 10] >>"));
  QPDFObjectHandle resources = pdf.Parse("<< /Shading << >> >>");
  resources.getKey("/Shading").replaceKey("/S", shading);
  if (!form.empty()) {
    QPDFObjectHandle names = QPDFObjectHandle::newDictionary();
    names.replaceKey(
        "/X", pdf.Stream(form, "<< /Subtype /Form " + dictionary + " >>"));
    resources.replaceKey("/XObject", names);
  }
  pdf.AddPage({content}, resources);
  return pdf.Interpret();
}

TEST(GeometryTest, DirectShadingsRecordTheirClipBounds) {
  const auto bounds = [](const PageInterpretation& page) {
    const ShadingUse& use = page.shadings.at(0);
    return use.has_bbox ? use.bbox : Box{-1, -1, -1, -1};
  };
  const Box none{-1, -1, -1, -1};
  EXPECT_EQ(bounds(InterpretShading("/S sh")), none);
  EXPECT_EQ(bounds(InterpretShading("2 2 6 6 re W n /S sh")),
            (Box{2, 2, 8, 8}));
  EXPECT_EQ(bounds(InterpretShading("0 0 5 5 re W n 3 3 9 9 re W* f /S sh")),
            (Box{3, 3, 5, 5}));
  EXPECT_EQ(bounds(InterpretShading("0 0 1 1 re W n 5 5 1 1 re W n /S sh")),
            (Box{5, 5, 5, 5}));
  // A clipping path without bounds keeps the earlier, larger clip.
  EXPECT_EQ(bounds(InterpretShading("2 2 6 6 re W n 0 0 m 1 /A l W n /S sh")),
            (Box{2, 2, 8, 8}));
  EXPECT_EQ(bounds(InterpretShading(Huge() + " 0 0 1 0 0 cm 0 0 " + Huge() +
                                    " 1 re W n /S sh")),
            none);
  EXPECT_EQ(bounds(InterpretShading("q 2 2 6 6 re W n Q /S sh")), none);
  EXPECT_EQ(bounds(InterpretShading("/X Do", "/S sh",
                                    "/Matrix [2 0 0 2 1 1] /BBox [0 0 3 3]")),
            (Box{1, 1, 7, 7}));
  EXPECT_EQ(
      bounds(InterpretShading(
          "/X Do", "/S sh",
          "/Matrix [" + Huge() + " 0 0 1 0 0] /BBox [0 0 " + Huge() + " 1]")),
      none);
}

}  // namespace
}  // namespace nvert_native
