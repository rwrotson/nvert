// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/interpret.h"

#include <cstddef>
#include <cstdio>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include <gtest/gtest.h>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFWriter.hh>

#include "tests/cpp/test_pdf.h"

namespace nvert_native {
namespace {

using ::nvert_native::testing::BlockerCodes;
using ::nvert_native::testing::DefaultLimits;
using ::nvert_native::testing::Raw;
using ::nvert_native::testing::TestPdf;

using Codes = std::vector<std::string>;

PageInterpretation InterpretContent(const std::string& content) {
  TestPdf pdf;
  pdf.AddPage({content});
  return pdf.Interpret();
}

PageInterpretation InterpretWithResources(const std::string& content,
                                          const std::string& resources) {
  TestPdf pdf;
  pdf.AddPage({content}, pdf.Parse(resources));
  return pdf.Interpret();
}

TEST(InterpretTest, PaintWithoutColorOperatorsUsesInitialBlack) {
  const PageInterpretation page = InterpretContent("0 0 m 10 10 l S");

  ASSERT_EQ(page.paints.size(), 1);
  const PaintUse& paint = page.paints[0];
  EXPECT_EQ(paint.kind, "path_stroke");
  EXPECT_FALSE(paint.uses_fill);
  EXPECT_TRUE(paint.uses_stroke);
  EXPECT_EQ(paint.stroke_source, -1);
  EXPECT_EQ(paint.fill_source, -1);
  EXPECT_EQ(paint.render_mode, -1);
  EXPECT_EQ(Raw(page, paint.start_span), "0");
  EXPECT_EQ(Raw(page, paint.operator_span), "S");
  EXPECT_TRUE(page.color_ops.empty());
  EXPECT_EQ(page.blocker_count, 0);
}

TEST(InterpretTest, InlineStencilUsesTheCurrentFillColor) {
  const std::string content =
      "0.2 g BI /W 3 /H 2 /IM true ID " + std::string("\xA5\x5F", 2) + " EI";
  const PageInterpretation page = InterpretContent(content);

  EXPECT_TRUE(BlockerCodes(page).empty());
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "stencil_mask");
  EXPECT_TRUE(page.paints[0].uses_fill);
  EXPECT_EQ(page.paints[0].fill_source, 0);
  ASSERT_EQ(page.images.size(), 1);
  EXPECT_FALSE(page.images[0].opaque);
}

TEST(InterpretTest, RgbFillRecordsOperandsAndPathStart) {
  const PageInterpretation page =
      InterpretContent("1 0.5 .25 rg 0 0 10 10 re f");

  ASSERT_EQ(page.color_ops.size(), 1);
  const ColorOp& op = page.color_ops[0];
  EXPECT_EQ(op.target, "fill");
  EXPECT_EQ(op.op, "rg");
  EXPECT_EQ(op.family, "DeviceRGB");
  EXPECT_EQ(op.resource, "");
  EXPECT_EQ(op.instruction, 0);
  EXPECT_EQ(op.space_source, 0);
  ASSERT_EQ(op.operand_spans.size(), 3);
  EXPECT_EQ(Raw(page, op.operand_spans[2]), ".25");
  EXPECT_EQ(Raw(page, op.first_span), "1");
  EXPECT_EQ(Raw(page, op.operator_span), "rg");
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "path_fill");
  EXPECT_EQ(page.paints[0].fill_source, 0);
  EXPECT_EQ(page.paints[0].instruction, 2);
}

TEST(InterpretTest, ColorStateContinuesAcrossContentStreams) {
  TestPdf pdf;
  pdf.AddPage({"0.2 0.4", " 0.6 RG", " 0 0 m 1 1 l S"});
  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.color_ops.size(), 1);
  const ColorOp& op = page.color_ops[0];
  EXPECT_NE(page.spans[op.operand_spans[0]].object_number,
            page.spans[op.operator_span].object_number);
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].stroke_source, 0);
  EXPECT_NE(page.spans[page.paints[0].operator_span].object_number,
            page.spans[op.operator_span].object_number);
}

TEST(InterpretTest, RestoreReturnsSavedColorAndTextState) {
  TestPdf pdf;
  pdf.AddPage({"q 0.5 g 1 Tr Q BT /F1 1 Tf (a) Tj ET 0 0 1 1 re f"},
              pdf.Parse("<< /Font << /F1 << /Type /Font /Subtype /Type1 "
                        "/BaseFont /Helvetica >> >> >>"));
  const PageInterpretation page = pdf.Interpret();

  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].kind, "text");
  EXPECT_EQ(page.paints[0].render_mode, 0);
  EXPECT_EQ(page.paints[0].fill_source, -1);
  EXPECT_EQ(page.paints[1].fill_source, -1);
}

TEST(InterpretTest, NamedColorSpaceResetsColorAndKeepsSpaceSource) {
  const PageInterpretation page = InterpretWithResources(
      "/CS0 cs 0 0 1 1 re f 1 0 0 sc 0 0 1 1 re f /DeviceGray CS 0.5 SC "
      "0 0 m 1 1 l S",
      "<< /ColorSpace << /CS0 [/DeviceRGB] >> >>");

  ASSERT_EQ(page.color_ops.size(), 4);
  EXPECT_EQ(page.color_ops[0].op, "cs");
  EXPECT_EQ(page.color_ops[0].resource, "/CS0");
  EXPECT_EQ(page.color_ops[0].family, "DeviceRGB");
  EXPECT_EQ(page.color_ops[1].op, "sc");
  EXPECT_EQ(page.color_ops[1].space_source, 0);
  EXPECT_EQ(page.color_ops[2].target, "stroke");
  EXPECT_EQ(page.color_ops[2].family, "DeviceGray");
  EXPECT_EQ(page.color_ops[3].space_source, 2);
  ASSERT_EQ(page.paints.size(), 3);
  EXPECT_EQ(page.paints[0].fill_source, 0);
  EXPECT_EQ(page.paints[1].fill_source, 1);
  EXPECT_EQ(page.paints[2].stroke_source, 3);
  EXPECT_EQ(page.blocker_count, 0);
}

TEST(InterpretTest, ResolvesEscapedNamesAndNameValuedSpaces) {
  const PageInterpretation page = InterpretWithResources(
      "/C#53#30 cs 0.1 0.2 0.3 scn /B#zz CS 1 SCN 0 0 1 1 re B",
      "<< /ColorSpace << /CS0 /DeviceRGB /B#23zz [/DeviceGray] >> >>");

  EXPECT_EQ(page.blocker_count, 0);
  ASSERT_EQ(page.color_ops.size(), 4);
  EXPECT_EQ(page.color_ops[0].resource, "/CS0");
  EXPECT_EQ(page.color_ops[0].family, "DeviceRGB");
  EXPECT_EQ(page.color_ops[2].family, "DeviceGray");
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "path_fill_stroke");
}

TEST(InterpretTest, DecodesHexEscapesAndKeepsInvalidOnes) {
  const PageInterpretation page = InterpretWithResources(
      "% comment\n/x#4a cs /x#4A cs /y#4 cs /z#g1 cs /w#1g cs",
      "<< /ColorSpace << /xJ /DeviceRGB /y#234 /DeviceGray "
      "/z#23g1 /DeviceGray /w#231g /DeviceGray >> >>");

  EXPECT_EQ(page.blocker_count, 0);
  ASSERT_EQ(page.color_ops.size(), 5);
  EXPECT_EQ(page.color_ops[1].resource, "/xJ");
  EXPECT_EQ(page.color_ops[2].resource, "/y#4");
  EXPECT_EQ(page.color_ops[3].family, "DeviceGray");
}

TEST(InterpretTest, InheritsResourcesFromPageTree) {
  TestPdf pdf;
  QPDFObjectHandle page = pdf.AddPage({"/CS0 cs 1 0 0 sc"});
  page.removeKey("/Resources");
  pdf.Pdf().getRoot().getKey("/Pages").replaceKey(
      "/Resources", pdf.Parse("<< /ColorSpace << /CS0 /DeviceRGB >> >>"));

  const PageInterpretation result = pdf.Interpret();

  EXPECT_EQ(result.blocker_count, 0);
  ASSERT_EQ(result.color_ops.size(), 2);
  EXPECT_EQ(result.color_ops[0].family, "DeviceRGB");
}

TEST(InterpretTest, NonDictionaryResourcesAreEmpty) {
  TestPdf pdf;
  pdf.AddPage({"/CS0 cs"}, QPDFObjectHandle::newInteger(1));

  EXPECT_EQ(BlockerCodes(pdf.Interpret()), Codes({"MISSING_RESOURCE"}));
}

TEST(InterpretTest, ClassifiesEveryPathPaintingOperator) {
  const PageInterpretation page = InterpretContent(
      "0 0 m S 0 0 m s 0 0 m f 0 0 m F 0 0 m f* 0 0 m B 0 0 m B* 0 0 m b "
      "0 0 m b* 0 0 m n f");

  const std::vector<std::string> kinds = {
      "path_stroke",      "path_stroke",      "path_fill",
      "path_fill",        "path_fill",        "path_fill_stroke",
      "path_fill_stroke", "path_fill_stroke", "path_fill_stroke",
      "path_fill"};
  ASSERT_EQ(page.paints.size(), kinds.size());
  for (std::size_t index = 0; index < kinds.size(); ++index) {
    EXPECT_EQ(page.paints[index].kind, kinds[index]) << index;
  }
  // A painting operator without a path starts at its own span.
  EXPECT_EQ(Raw(page, page.paints.back().start_span), "f");
}

TEST(InterpretTest, ClippingKeepsThePathObjectOpen) {
  const PageInterpretation page =
      InterpretContent("0 0 10 10 re W n 1 g 5 5 m 6 6 l h f");

  EXPECT_EQ(page.blocker_count, 0);
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(Raw(page, page.paints[0].start_span), "5");
}

using RenderModeCase = std::tuple<int, bool, bool>;
class TextRenderModeTest : public ::testing::TestWithParam<RenderModeCase> {};

TEST_P(TextRenderModeTest, SelectsFillAndStrokeUses) {
  const auto [mode, fill, stroke] = GetParam();
  const PageInterpretation page = InterpretWithResources(
      "BT /F1 12 Tf " + std::to_string(mode) + " Tr (x) Tj ET",
      "<< /Font << /F1 << /Subtype /TrueType >> >> >>");

  EXPECT_EQ(page.blocker_count, 0);
  if (!fill && !stroke) {
    EXPECT_TRUE(page.paints.empty());
    return;
  }
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].render_mode, mode);
  EXPECT_EQ(page.paints[0].uses_fill, fill);
  EXPECT_EQ(page.paints[0].uses_stroke, stroke);
}

INSTANTIATE_TEST_SUITE_P(
    AllModes, TextRenderModeTest,
    ::testing::Values(std::tuple{0, true, false}, std::tuple{1, false, true},
                      std::tuple{2, true, true}, std::tuple{3, false, false},
                      std::tuple{4, true, false}, std::tuple{5, false, true},
                      std::tuple{6, true, true}, std::tuple{7, false, false}));

TEST(InterpretTest, EveryTextShowOperatorPaintsFromItsFirstOperand) {
  const PageInterpretation page = InterpretWithResources(
      "BT /F1 12 Tf (a) Tj [(b) -20 (c)] TJ (d) ' 1 2 (e) \" ET",
      "<< /Font << /F1 << /Subtype /Type1 >> >> >>");

  ASSERT_EQ(page.paints.size(), 4);
  EXPECT_EQ(Raw(page, page.paints[0].start_span), "(a)");
  EXPECT_EQ(Raw(page, page.paints[1].start_span), "[");
  EXPECT_EQ(Raw(page, page.paints[2].start_span), "(d)");
  EXPECT_EQ(Raw(page, page.paints[3].start_span), "1");
  EXPECT_EQ(Raw(page, page.paints[3].operator_span), "\"");
}

TEST(InterpretTest, ReportsTextAndFontProblems) {
  EXPECT_EQ(BlockerCodes(InterpretWithResources(
                "BT /F3 12 Tf (a) Tj ET",
                "<< /Font << /F3 << /Subtype /Type3 >> >> >>")),
            Codes({"UNSUPPORTED_TYPE3_FONT"}));
  // Viewers substitute a missing font, so its text keeps a recolorable color.
  EXPECT_EQ(BlockerCodes(InterpretContent("BT /F9 12 Tf 1 g (a) Tj ET")),
            Codes{});
  for (const char* font :
       {"BT 12 /F1 Tf ET", "BT /F1 Tf ET", "BT /F1 /F2 Tf ET"}) {
    EXPECT_EQ(BlockerCodes(InterpretContent(font)), Codes({"INVALID_CONTENT"}))
        << font;
  }
  EXPECT_EQ(BlockerCodes(InterpretContent("(a) Tj")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("BT BT ET")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("ET")), Codes({"INVALID_CONTENT"}));
  for (const char* mode : {"8 Tr", "-1 Tr", "1.0 Tr", "100 Tr", "Tr"}) {
    EXPECT_EQ(BlockerCodes(InterpretContent(std::string("BT ") + mode + " ET")),
              Codes({"INVALID_CONTENT"}))
        << mode;
  }
}

TEST(InterpretTest, ClassifiesXObjectInvocations) {
  TestPdf pdf;
  const QPDFObjectHandle resources = pdf.Parse("<< /XObject << >> >>");
  QPDFObjectHandle xobjects = resources.getKey("/XObject");
  xobjects.replaceKey(
      "/Im", pdf.Stream("x", "<< /Subtype /Image /Width 1 /Height 1 >>"));
  xobjects.replaceKey(
      "/Mask",
      pdf.Stream("x", "<< /Subtype /Image /ImageMask true /Width 1 >>"));
  xobjects.replaceKey("/Odd",
                      pdf.Stream("x", "<< /Subtype /Image /ImageMask 1 >>"));
  xobjects.replaceKey("/Fm", pdf.Stream("", "<< /Subtype /Form >>"));
  xobjects.replaceKey("/Ps", pdf.Stream("", "<< /Subtype /PS >>"));
  xobjects.replaceKey("/Bad", pdf.Parse("<< /Subtype /Image >>"));
  pdf.AddPage({"/Im Do 1 g /Mask Do /Odd Do /Fm Do /Ps Do /Bad Do /None Do "
               "1 Do /Im /Im Do"},
              resources);

  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(page.images_skipped, 2);
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "stencil_mask");
  EXPECT_EQ(page.paints[0].fill_source, 0);
  EXPECT_EQ(Raw(page, page.paints[0].start_span), "/Mask");
  EXPECT_EQ(page.invocations.size(), 2);
  EXPECT_EQ(page.invocations[1].kind, "form");
  EXPECT_EQ(BlockerCodes(page),
            Codes({"UNSUPPORTED_FORM_CONTEXT", "MISSING_RESOURCE",
                   "MISSING_RESOURCE", "INVALID_CONTENT", "INVALID_CONTENT"}));
}

TEST(InterpretTest, CountsGraphicsStatesAndRejectsMissingOnes) {
  const PageInterpretation page =
      InterpretWithResources("/GS0 gs /GS1 gs 1 gs /GS0 /GS0 gs",
                             "<< /ExtGState << /GS0 << /CA 0.5 >> >> >>");

  EXPECT_EQ(page.graphics_state_uses, 4);
  EXPECT_EQ(BlockerCodes(page),
            Codes({"MISSING_RESOURCE", "INVALID_CONTENT", "INVALID_CONTENT"}));
}

TEST(InterpretTest, RecordsBlendModesWithInversionDuals) {
  const PageInterpretation page = InterpretWithResources(
      "/N gs /C gs /A gs /M gs /X gs /E gs /I gs /D gs /S gs",
      "<< /ExtGState << /N << /BM /Normal /ca 0.5 >> /C << /BM /Compatible >> "
      "/A << /BM [/Normal /Compatible] >> /M << /BM /Multiply >> "
      "/X << /BM [/Normal /Screen] >> /E << /BM [] >> /I << /BM 1 >> "
      "/D << /BM /Difference >> /S << /BM [/Luminosity /SoftLight] >> >> >>");

  EXPECT_EQ(BlockerCodes(page),
            Codes({"UNSUPPORTED_BLEND_MODE", "UNSUPPORTED_BLEND_MODE",
                   "UNSUPPORTED_BLEND_MODE", "UNSUPPORTED_BLEND_MODE"}));
  EXPECT_EQ(page.blockers[0].message, "blend mode has no inversion dual");
  ASSERT_EQ(page.blends.size(), 2);
  EXPECT_EQ(page.blends[0].resource, "/M");
  EXPECT_EQ(page.blends[0].modes, Codes({"/Multiply"}));
  EXPECT_EQ(page.blends[0].state_object, 0);
  EXPECT_EQ(page.blends[1].modes, Codes({"/Normal", "/Screen"}));
  EXPECT_EQ(Raw(page, page.blends[1].operator_span), "gs");
  EXPECT_FALSE(page.blends[1].protected_role);
}

TEST(InterpretTest, RejectsBlendModesInSubtractiveGroups) {
  TestPdf pdf;
  const QPDFObjectHandle resources =
      pdf.Parse("<< /ExtGState << /M << /BM /Multiply >> >> /XObject << >> >>");
  resources.getKey("/XObject")
      .replaceKey("/Rgb",
                  pdf.Stream("/M gs",
                             "<< /Subtype /Form /Group << /CS /DeviceRGB "
                             ">> /Resources << /ExtGState << /M << /BM "
                             "/Multiply >> >> >> >>"));
  QPDFObjectHandle page = pdf.AddPage({"/M gs /Rgb Do"}, resources);
  page.replaceKey("/Group", pdf.Parse("<< /CS /DeviceCMYK >>"));

  const PageInterpretation result = pdf.Interpret();

  EXPECT_EQ(BlockerCodes(result), Codes({"UNSUPPORTED_BLEND_MODE"}));
  EXPECT_EQ(result.blockers[0].message,
            "non-normal blend mode in a subtractive group");
  ASSERT_EQ(result.blends.size(), 1);
  EXPECT_EQ(result.blends[0].invocation, 1);
}

TEST(InterpretTest, GraphicsStateFontTracksType3AcrossSaveRestore) {
  const PageInterpretation page = InterpretWithResources(
      "/T gs q /N gs BT (a) Tj ET Q BT (b) Tj ET",
      "<< /ExtGState << /T << /Font [<< /Subtype /Type3 >> 12] >> "
      "/N << /Font [<< /Subtype /Type1 >> 12] >> >> >>");

  EXPECT_EQ(BlockerCodes(page), Codes({"UNSUPPORTED_TYPE3_FONT"}));
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].kind, "text");
}

TEST(InterpretTest, RejectsInvalidGraphicsStateFonts) {
  const PageInterpretation page = InterpretWithResources(
      "/A gs /B gs /C gs /D gs",
      "<< /ExtGState << /A << /Font [] >> /B << /Font [1 12] >> "
      "/C << /Font [<< /Subtype /Type1 >> /Big] >> "
      "/D << /Font 1 >> >> >>");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT", "INVALID_CONTENT",
                                       "INVALID_CONTENT", "INVALID_CONTENT"}));
}

TEST(InterpretTest, RejectsUnsupportedColorSpaces) {
  const std::string resources =
      "<< /ColorSpace << /Icc [/ICCBased 5 0 R] /Pat [/Pattern /DeviceRGB] "
      "/Name /Lab /Num 3 /Empty [] >> >>";
  const PageInterpretation page = InterpretWithResources(
      "0 0 0 1 k /DeviceCMYK CS /Icc cs /Pat cs /Pattern CS /Name cs /Num cs "
      "/Empty cs /Gone cs",
      resources);

  EXPECT_EQ(BlockerCodes(page),
            Codes({"UNSUPPORTED_COLOR_SPACE", "UNSUPPORTED_COLOR_SPACE",
                   "UNSUPPORTED_COLOR_SPACE", "UNSUPPORTED_COLOR_SPACE",
                   "MISSING_RESOURCE"}));
  ASSERT_EQ(page.color_ops.size(), 9);
  EXPECT_EQ(page.color_ops[0].family, "DeviceCMYK");
  EXPECT_EQ(page.color_ops[2].family, "ICCBased");
  EXPECT_EQ(page.color_ops[3].family, "Pattern");
  EXPECT_EQ(page.color_ops[8].family, "Missing");
}

TEST(InterpretTest, RejectsMalformedColorSpaceArrays) {
  const PageInterpretation page = InterpretWithResources(
      "/Num cs /Extra cs 0.5 G",
      "<< /ColorSpace << /Num [1] /Extra [/DeviceRGB /DeviceGray] >> >>");

  EXPECT_EQ(BlockerCodes(page),
            Codes({"UNSUPPORTED_COLOR_SPACE", "UNSUPPORTED_COLOR_SPACE"}));
  EXPECT_EQ(page.color_ops[0].family, "Unknown");
  EXPECT_EQ(page.color_ops[1].family, "DeviceRGB");
  EXPECT_EQ(page.color_ops[2].target, "stroke");
}

TEST(InterpretTest, UnsupportedSpaceSkipsComponentCountCheck) {
  const PageInterpretation page =
      InterpretWithResources("/Icc cs 0.1 0.2 0.3 0.4 0.5 sc",
                             "<< /ColorSpace << /Icc [/ICCBased 5 0 R] >> >>");

  EXPECT_EQ(BlockerCodes(page), Codes({"UNSUPPORTED_COLOR_SPACE"}));
  EXPECT_EQ(page.color_ops.size(), 2);
}

TEST(InterpretTest, RejectsPatternColorsAndDefaultSpaces) {
  EXPECT_EQ(BlockerCodes(InterpretContent("/P0 scn")),
            Codes({"UNSUPPORTED_PATTERN"}));
  // The services layer resolves default color spaces.
  for (const char* key : {"/DefaultGray", "/DefaultRGB", "/DefaultCMYK"}) {
    EXPECT_EQ(
        BlockerCodes(InterpretWithResources(
            "", std::string("<< /ColorSpace << ") + key + " /DeviceRGB >> >>")),
        Codes{})
        << key;
  }
  EXPECT_EQ(InterpretWithResources("", "<< /ColorSpace 1 >>").blocker_count, 0);
}

TEST(InterpretTest, RejectsInvalidColorOperands) {
  for (const char* content : {"1 2 g", "/X g", "1 rg", "1 2 3 K", "cs", "1 cs",
                              "1 2 sc", "/CS0 sc", "(x) SC"}) {
    const PageInterpretation page = InterpretContent(content);
    const Codes expected = std::string(content) == "/CS0 sc"
                               ? Codes({"UNSUPPORTED_PATTERN"})
                               : Codes({"INVALID_CONTENT"});
    EXPECT_EQ(BlockerCodes(page), expected) << content;
  }
}

TEST(InterpretTest, AcceptsColorOperatorsInsidePathObjects) {
  const PageInterpretation page = InterpretContent("0 0 m 1 g 1 1 l f");

  EXPECT_EQ(BlockerCodes(page), Codes{});
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.paints[0].fill_source, 0);
}

TEST(InterpretTest, ReportsStructuralContentErrors) {
  EXPECT_EQ(BlockerCodes(InterpretContent("Q")), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("1 0 0")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("[1 2")), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("] 1 g")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("{ 1 g }")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("} 1 g")),
            Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("[1 g] TJ")),
            Codes({"INVALID_CONTENT"}));
  for (const char* op : {"d0", "d1", "ID", "EI", "EX"}) {
    EXPECT_EQ(BlockerCodes(InterpretContent(op)), Codes({"INVALID_CONTENT"}))
        << op;
  }
}

TEST(InterpretTest, AcceptsNestedOperandsAndMarkedContent) {
  const PageInterpretation page = InterpretContent(
      "/Span << /MCID 0 /A [1 [2] << /B true >>] >> BDC 1 0 0 1 0 0 cm "
      "[3 1] 0 d 2 w 1 J 1 j 4 M /Perceptual ri 0.5 i /Tag MP /Tag "
      "<< /C null >> DP EMC /Tag BMC EMC");

  EXPECT_EQ(page.blocker_count, 0);
  EXPECT_TRUE(page.paints.empty());
}

TEST(InterpretTest, RejectsShadingsInlineImagesAndUnknownOperators) {
  EXPECT_EQ(BlockerCodes(InterpretContent("/Sh sh")),
            Codes({"MISSING_RESOURCE"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("foo")),
            Codes({"UNSUPPORTED_OPERATOR"}));
  EXPECT_EQ(InterpretContent("BX foo BX bar EX EX").blocker_count, 0);

  const PageInterpretation inline_image =
      InterpretContent("1 g BI /W 1 /H 1 ID x EI");
  EXPECT_EQ(BlockerCodes(inline_image), Codes({"UNSUPPORTED_INLINE_IMAGE"}));
  EXPECT_EQ(Raw(inline_image, inline_image.spans.size() - 1), "BI");
}

TEST(InterpretTest, ContinuesAfterFixedLengthInlineImage) {
  const PageInterpretation page = InterpretContent(
      "1 g BI /W 1 /H 1 /CS /G /BPC 8 ID x % image end\nEI "
      "0.5 g 0 0 1 1 re f");

  EXPECT_TRUE(page.blockers.empty());
  EXPECT_EQ(page.images_skipped, 1);
  ASSERT_EQ(page.images.size(), 1);
  EXPECT_EQ(page.images[0].object_number, 0);
  EXPECT_EQ(Raw(page, page.images[0].operator_span), "BI");
  ASSERT_EQ(page.color_ops.size(), 2);
  EXPECT_EQ(page.color_ops[1].op, "g");
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(Raw(page, page.spans.size() - 1), "f");
}

TEST(InterpretTest, RejectsInlineImageInsideAnOperand) {
  const PageInterpretation page =
      InterpretContent("[ BI /W 1 /H 1 /CS /G /BPC 8 ID x EI ]");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(
      BlockerCodes(InterpretContent("1 BI /W 1 /H 1 /CS /G /BPC 8 ID x EI")),
      Codes({"INVALID_CONTENT"}));
}

TEST(InterpretTest, InlineImageUsesGraphicsStateTransparency) {
  const PageInterpretation page =
      InterpretWithResources("/Half gs BI /W 1 /H 1 /CS /G /BPC 8 ID x EI",
                             "<< /ExtGState << /Half << /ca 0.5 >> >> >>");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.images.size(), 1);
  EXPECT_FALSE(page.images[0].opaque);
  EXPECT_TRUE(page.images[0].has_bbox);
}

TEST(InterpretTest, RecordsExecutedShadingsAndRenderingState) {
  TestPdf pdf;
  const QPDFObjectHandle shading = pdf.Pdf().makeIndirectObject(
      pdf.Parse("<< /ShadingType 2 /ColorSpace /DeviceRGB "
                "/Coords [0 0 10 10] >>"));
  QPDFObjectHandle pattern =
      pdf.Pdf().makeIndirectObject(pdf.Parse("<< /PatternType 2 >>"));
  pattern.replaceKey("/Shading", shading);
  const QPDFObjectHandle resources =
      pdf.Parse("<< /Shading << >> /Pattern << >> >>");
  resources.getKey("/Shading").replaceKey("/S0", shading);
  resources.getKey("/Pattern").replaceKey("/P0", pattern);
  pdf.AddPage({"/S0 sh /Pattern cs /P0 scn 0 0 10 10 re f"}, resources);

  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(page.blocker_count, 0);
  ASSERT_EQ(page.shadings.size(), 2);
  EXPECT_EQ(page.shadings[0].kind, "direct");
  EXPECT_EQ(page.shadings[0].resource, "/S0");
  EXPECT_EQ(page.shadings[0].shading_object, shading.getObjGen().getObj());
  EXPECT_EQ(page.shadings[1].kind, "pattern");
  EXPECT_EQ(page.shadings[1].resource, "/P0");
  EXPECT_EQ(page.shadings[1].pattern_object, pattern.getObjGen().getObj());
}

TEST(InterpretTest, RecordsDirectShadingsOfIndirectPatterns) {
  TestPdf pdf;
  const QPDFObjectHandle pattern = pdf.Pdf().makeIndirectObject(
      pdf.Parse("<< /PatternType 2 /Shading << /ShadingType 2 "
                "/ColorSpace /DeviceRGB /Coords [0 0 10 10] >> >>"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Pattern << >> >>");
  resources.getKey("/Pattern").replaceKey("/P0", pattern);
  resources.getKey("/Pattern")
      .replaceKey(
          "/P1",
          pdf.Parse("<< /PatternType 2 /Shading << /ShadingType 2 >> >>"));
  pdf.AddPage({"/Pattern cs /P0 scn 0 0 10 10 re f /P1 scn 0 0 1 1 re f"},
              resources);

  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(BlockerCodes(page), Codes({"UNSUPPORTED_SHADING"}));
  ASSERT_EQ(page.shadings.size(), 1);
  EXPECT_EQ(page.shadings[0].shading_object, 0);
  EXPECT_EQ(page.shadings[0].pattern_object, pattern.getObjGen().getObj());
}

TEST(InterpretTest, RejectsInvalidShadingOperandsAndResources) {
  EXPECT_EQ(BlockerCodes(InterpretContent("sh")), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(BlockerCodes(InterpretContent("1 sh")), Codes({"INVALID_CONTENT"}));
  const PageInterpretation direct = InterpretWithResources(
      "/S0 sh", "<< /Shading << /S0 << /ShadingType 2 >> >> >>");
  EXPECT_EQ(direct.blocker_count, 0);
  ASSERT_EQ(direct.shadings.size(), 1);
  EXPECT_EQ(direct.shadings[0].shading_object, 0);
  TestPdf pdf;
  const QPDFObjectHandle bad =
      pdf.Pdf().makeIndirectObject(pdf.Parse("<< /ShadingType 8 >>"));
  const QPDFObjectHandle resources = pdf.Parse("<< /Shading << >> >>");
  resources.getKey("/Shading").replaceKey("/Bad", bad);
  pdf.AddPage({"/Bad sh"}, resources);
  EXPECT_EQ(BlockerCodes(pdf.Interpret()), Codes({"UNSUPPORTED_SHADING"}));
}

TEST(InterpretTest, RecordsIndirectMeshShadingStream) {
  TestPdf pdf;
  const QPDFObjectHandle shading =
      pdf.Stream(std::string(4, '\0'),
                 "<< /ShadingType 5 /ColorSpace /DeviceRGB "
                 "/BitsPerCoordinate 8 /BitsPerComponent 8 "
                 "/VerticesPerRow 2 "
                 "/Decode [0 1 0 1 0 1 0 1 0 1] >>");
  const QPDFObjectHandle resources = pdf.Parse("<< /Shading << >> >>");
  resources.getKey("/Shading").replaceKey("/Mesh", shading);
  pdf.AddPage({"/Mesh sh"}, resources);

  const PageInterpretation page = pdf.Interpret();

  EXPECT_EQ(page.blocker_count, 0);
  ASSERT_EQ(page.shadings.size(), 1);
  EXPECT_EQ(page.shadings[0].shading_object, shading.getObjGen().getObj());
}

TEST(InterpretTest, CapsRecordedBlockersButCountsAll) {
  std::string content;
  for (int index = 0; index < 70; ++index) content += "foo ";

  const PageInterpretation page = InterpretContent(content);

  EXPECT_EQ(page.blocker_count, 70);
  EXPECT_EQ(page.blockers.size(), kMaxRecordedBlockers);
  EXPECT_EQ(page.blockers[0].span, 0);
  EXPECT_EQ(page.blockers[0].message, "unknown operator");
}

TEST(InterpretTest, HandlesEmptyAndAbsentContents) {
  TestPdf pdf;
  pdf.AddPage({});
  pdf.AddPage({"", ""});

  EXPECT_TRUE(pdf.Interpret(0).spans.empty());
  const PageInterpretation empty = pdf.Interpret(1);
  EXPECT_TRUE(empty.spans.empty());
  EXPECT_EQ(empty.page_index, 1);
}

TEST(InterpretTest, EnforcesLimits) {
  InterpretLimits limits = DefaultLimits();
  limits.max_stack_depth = 2;
  TestPdf pdf;
  pdf.AddPage({"q q q"});
  pdf.AddPage({"[[[1]]] TJ"});
  pdf.AddPage({"1 2 3 4 5 6 7 8 9"});

  EXPECT_THROW(
      {
        try {
          pdf.Interpret(limits, 0);
        } catch (const std::runtime_error& error) {
          EXPECT_STREQ(error.what(), "RESOURCE_LIMIT: graphics state depth");
          throw;
        }
      },
      std::runtime_error);
  EXPECT_THROW(pdf.Interpret(limits, 1), std::runtime_error);
  limits.max_operands = 4;
  EXPECT_THROW(pdf.Interpret(limits, 2), std::runtime_error);
  for (std::size_t InterpretLimits::* const field :
       {&InterpretLimits::max_decoded_bytes, &InterpretLimits::max_tokens,
        &InterpretLimits::max_streams, &InterpretLimits::max_stack_depth,
        &InterpretLimits::max_operands, &InterpretLimits::max_form_depth,
        &InterpretLimits::max_invocations}) {
    InterpretLimits invalid = DefaultLimits();
    invalid.*field = 0;
    EXPECT_THROW(pdf.Interpret(invalid, 0), std::invalid_argument);
  }
  EXPECT_THROW(pdf.Interpret(DefaultLimits(), 9), std::invalid_argument);
}

TEST(InterpretTest, OpensFilesWithoutRecovery) {
  TestPdf pdf;
  pdf.AddPage({"1 g 0 0 1 1 re f"});
  const std::string path = ::testing::TempDir() + "nvert-interpret-test.pdf";
  QPDFWriter writer(pdf.Pdf(), path.c_str());
  writer.write();

  const std::vector<PageInterpretation> pages =
      InterpretPages(path, {0, 0}, DefaultLimits());

  std::remove(path.c_str());
  ASSERT_EQ(pages.size(), 2);
  EXPECT_EQ(pages[1].paints.size(), 1);
  EXPECT_THROW(InterpretPages(path, {0}, InterpretLimits{}),
               std::invalid_argument);
}

}  // namespace
}  // namespace nvert_native
