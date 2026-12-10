// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <cstddef>
#include <cstdint>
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
using ::nvert_native::testing::Raw;
using ::nvert_native::testing::TestPdf;

using Codes = std::vector<std::string>;

// Builds a page whose resources name Forms, fonts, and other resources.
class InvocationPdf {
 public:
  InvocationPdf() : resources_(pdf_.Parse("<< >>")) {}

  TestPdf& Pdf() { return pdf_; }

  QPDFObjectHandle Form(const std::string& name, const std::string& content,
                        const std::string& dictionary = "<< >>") {
    QPDFObjectHandle form = pdf_.Stream(content, dictionary);
    form.getDict().replaceKey("/Subtype", QPDFObjectHandle::newName("/Form"));
    Category("/XObject").replaceKey(name, form);
    return form;
  }

  // Adds a Type 3 font whose Differences map each glyph name, in order,
  // from code 97 ("a").
  QPDFObjectHandle Type3(
      const std::string& name,
      const std::vector<std::pair<std::string, std::string>>& glyphs) {
    QPDFObjectHandle font = pdf_.Parse(
        "<< /Type /Font /Subtype /Type3 /CharProcs << >> "
        "/Encoding << /Differences [97] >> >>");
    QPDFObjectHandle procs = font.getKey("/CharProcs");
    QPDFObjectHandle differences =
        font.getKey("/Encoding").getKey("/Differences");
    for (const auto& [glyph, content] : glyphs) {
      procs.replaceKey(glyph, pdf_.Stream(content));
      differences.appendItem(QPDFObjectHandle::newName(glyph));
    }
    Category("/Font").replaceKey(name, font);
    return font;
  }

  QPDFObjectHandle Category(const std::string& category) {
    if (!resources_.hasKey(category)) {
      resources_.replaceKey(category, QPDFObjectHandle::newDictionary());
    }
    return resources_.getKey(category);
  }

  PageInterpretation Interpret(const std::string& content) {
    pdf_.AddPage({content}, resources_);
    return pdf_.Interpret();
  }

  PageInterpretation Interpret(const std::string& content,
                               const InterpretLimits& limits) {
    pdf_.AddPage({content}, resources_);
    return pdf_.Interpret(limits);
  }

 private:
  TestPdf pdf_;
  QPDFObjectHandle resources_;
};

std::string RawOrigin(const PageInterpretation& page, std::int64_t span) {
  return Raw(page, static_cast<std::size_t>(span));
}

TEST(InvocationTest, FormInheritsCallerColorAndLeavesItUnchanged) {
  InvocationPdf pdf;
  const QPDFObjectHandle form =
      pdf.Form("/Fm", "0 0 1 1 re f 0 g 0 0 1 1 re f /Im Do",
               "<< /Resources << /XObject << >> >> >>");
  form.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/Im", pdf.Pdf().Stream("x", "<< /Subtype /Image >>"));

  const PageInterpretation page = pdf.Interpret("1 0 0 rg /Fm Do 0 0 1 1 re f");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.invocations.size(), 2);
  const Invocation& page_level = page.invocations[0];
  EXPECT_EQ(page_level.kind, "page");
  EXPECT_EQ(page_level.parent, -1);
  EXPECT_EQ(page_level.caller_span, -1);
  const Invocation& nested = page.invocations[1];
  EXPECT_EQ(nested.kind, "form");
  EXPECT_EQ(nested.parent, 0);
  EXPECT_EQ(nested.resource, "/Fm");
  EXPECT_EQ(nested.depth, 1);
  EXPECT_EQ(nested.object_number, form.getObjectID());
  EXPECT_EQ(RawOrigin(page, nested.caller_span), "Do");
  EXPECT_EQ(nested.first_span, page_level.span_count);
  EXPECT_EQ(nested.first_span + nested.span_count, page.spans.size());
  EXPECT_EQ(page.spans[nested.first_span].object_number, form.getObjectID());
  EXPECT_EQ(page.spans[nested.first_span].offset, 0);
  EXPECT_EQ(page.images_skipped, 1);

  ASSERT_EQ(page.color_ops.size(), 2);
  EXPECT_EQ(page.color_ops[0].invocation, 0);
  EXPECT_EQ(page.color_ops[1].invocation, 1);
  EXPECT_LT(page.color_ops[0].instruction, page.color_ops[1].instruction);
  ASSERT_EQ(page.paints.size(), 3);
  EXPECT_EQ(page.paints[0].invocation, 1);
  EXPECT_EQ(page.paints[0].fill_source, 0);
  EXPECT_EQ(page.paints[1].invocation, 1);
  EXPECT_EQ(page.paints[1].fill_source, 1);
  EXPECT_EQ(page.paints[2].invocation, 0);
  EXPECT_EQ(page.paints[2].fill_source, 0);
}

TEST(InvocationTest, FormWithoutResourcesUsesTheCallerResources) {
  InvocationPdf pdf;
  pdf.Category("/ColorSpace")
      .replaceKey("/CS0", pdf.Pdf().Parse("[/DeviceRGB]"));
  pdf.Form("/Inherit", "/CS0 cs 1 0 0 sc 0 0 1 1 re f");
  pdf.Form("/Own", "/CS0 cs", "<< /Resources << >> >>");

  const PageInterpretation page = pdf.Interpret("/Inherit Do /Own Do");

  EXPECT_EQ(BlockerCodes(page), Codes({"MISSING_RESOURCE"}));
  ASSERT_EQ(page.paints.size(), 1);
  EXPECT_EQ(page.color_ops[page.paints[0].fill_source].family, "DeviceRGB");
}

TEST(InvocationTest, FormContinuesAfterFixedLengthInlineImage) {
  InvocationPdf pdf;
  pdf.Form("/Fm",
           "BI /W 1 /H 1 /CS /G /BPC 8 ID x EI "
           "0.5 g 0 0 1 1 re f");

  const PageInterpretation page = pdf.Interpret("/Fm Do");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.images.size(), 1);
  EXPECT_EQ(page.images[0].invocation, 1);
  EXPECT_EQ(page.images_skipped, 1);
  ASSERT_EQ(page.color_ops.size(), 1);
  EXPECT_EQ(page.color_ops[0].invocation, 1);
  EXPECT_EQ(Raw(page, page.paints[0].operator_span), "f");
  EXPECT_EQ(Raw(page, page.images[0].operator_span), "BI");
}

TEST(InvocationTest, NestedFormsRecordTheirParentsAndDepth) {
  InvocationPdf pdf;
  const QPDFObjectHandle inner =
      pdf.Pdf().Stream("0 0 1 1 re S", "<< /Subtype /Form /Resources << >> >>");
  const QPDFObjectHandle outer = pdf.Form(
      "/Outer", "0.5 G /Inner Do",
      "<< /Resources << /XObject << >> >> /Group << /S /Transparency >> >>");
  outer.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/Inner", inner);

  const PageInterpretation page = pdf.Interpret("/Outer Do /Outer Do");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.invocations.size(), 5);
  EXPECT_EQ(page.invocations[2].parent, 1);
  EXPECT_EQ(page.invocations[2].depth, 2);
  EXPECT_EQ(page.invocations[2].resource, "/Inner");
  EXPECT_EQ(page.invocations[3].parent, 0);
  EXPECT_EQ(page.invocations[4].parent, 3);
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].invocation, 2);
  EXPECT_EQ(page.color_ops[page.paints[0].stroke_source].invocation, 1);
  EXPECT_EQ(page.color_ops[page.paints[1].stroke_source].invocation, 3);
}

TEST(InvocationTest, RejectsRecursiveForms) {
  InvocationPdf pdf;
  const QPDFObjectHandle first =
      pdf.Form("/A", "/B Do", "<< /Resources << /XObject << >> >> >>");
  const QPDFObjectHandle second = pdf.Pdf().Stream(
      "/A Do", "<< /Subtype /Form /Resources << /XObject << >> >> >>");
  first.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/B", second);
  second.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/A", first);

  const PageInterpretation page = pdf.Interpret("/A Do");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(page.invocations.size(), 3);
}

TEST(InvocationTest, ReportsFormLevelConditionsAtTheCaller) {
  InvocationPdf pdf;
  pdf.Form("/Fm", "1 2",
           "<< /Resources << /ColorSpace << /DefaultCMYK /DeviceCMYK >> >> "
           "/Group << /S /Transparency /CS /Indexed >> >>");
  pdf.Form("/Gray", "", "<< /Group << /S /Transparency /CS /DeviceGray >> >>");
  pdf.Form("/Rgb", "", "<< /Group << /S /Transparency /CS /DeviceRGB >> >>");

  const PageInterpretation page = pdf.Interpret("/Fm Do /Gray Do /Rgb Do");

  EXPECT_EQ(BlockerCodes(page),
            Codes({"UNSUPPORTED_COLOR_SPACE", "INVALID_CONTENT"}));
  for (const Blocker& blocker : page.blockers) {
    EXPECT_EQ(RawOrigin(page, blocker.span), "Do");
  }
}

TEST(InvocationTest, RunsSoftMasksOnceInTheProtectedRole) {
  InvocationPdf pdf;
  const QPDFObjectHandle shared = pdf.Form("/Fm", "0 0 1 1 re f");
  const QPDFObjectHandle group = pdf.Pdf().Stream(
      "0 g 0 0 1 1 re f /Fm Do /Sh sh foo BT /T 1 Tf (a) Tj ET",
      "<< /Subtype /Form >>");
  pdf.Type3("/T", {{"/a", "0 0 d0 1 g 0 0 1 1 re f"}});
  QPDFObjectHandle states = pdf.Category("/ExtGState");
  states.replaceKey("/M", pdf.Pdf().Parse("<< /SMask << /S /Luminosity >> >>"));
  states.getKey("/M").getKey("/SMask").replaceKey("/G", group);
  states.replaceKey("/None", pdf.Pdf().Parse("<< /SMask /None >>"));
  states.replaceKey("/Bad", pdf.Pdf().Parse("<< /SMask << /S /Alpha >> >>"));

  const PageInterpretation page =
      pdf.Interpret("/M gs /None gs /M gs /Bad gs /Fm Do BT /T 1 Tf (a) Tj ET");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT"}));
  std::vector<std::string> kinds;
  kinds.reserve(page.invocations.size());
  for (const Invocation& invocation : page.invocations) {
    kinds.push_back(invocation.kind);
  }
  EXPECT_EQ(kinds, Codes({"page", "soft_mask", "form", "type3_glyph", "form",
                          "type3_glyph"}));
  EXPECT_EQ(page.invocations[1].object_number, group.getObjectID());
  EXPECT_EQ(RawOrigin(page, page.invocations[1].caller_span), "gs");
  EXPECT_EQ(page.invocations[2].parent, 1);
  EXPECT_EQ(page.invocations[4].object_number, shared.getObjectID());
  EXPECT_EQ(page.invocations[4].parent, 0);
  for (const ColorOp& op : page.color_ops) {
    EXPECT_GE(op.invocation, 4);
  }
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].invocation, 4);
  EXPECT_EQ(page.paints[1].invocation, 5);
}

TEST(InvocationTest, AbsoluteIntentBlocksInheritedGlyphColors) {
  InvocationPdf pdf;
  pdf.Type3("/T", {{"/a",
                    "1 0 0 0 1 1 d1 /AbsoluteColorimetric ri "
                    "0 0 1 1 re f"}});

  EXPECT_EQ(BlockerCodes(pdf.Interpret("BT /T 1 Tf (a) Tj ET")),
            Codes({"UNSUPPORTED_COLOR_SPACE"}));
}

QPDFObjectHandle Pattern(InvocationPdf& pdf, const std::string& name,
                         const std::string& content, int paint_type) {
  QPDFObjectHandle pattern = pdf.Pdf().Stream(
      content, "<< /PatternType 1 /PaintType " + std::to_string(paint_type) +
                   " /TilingType 1 /BBox [0 0 1 1] /XStep 1 /YStep 1 "
                   "/Resources << >> >>");
  pdf.Category("/Pattern").replaceKey(name, pattern);
  return pattern;
}

std::vector<std::string> Kinds(const PageInterpretation& page) {
  std::vector<std::string> kinds;
  kinds.reserve(page.invocations.size());
  for (const Invocation& invocation : page.invocations) {
    kinds.push_back(invocation.kind);
  }
  return kinds;
}

TEST(InvocationTest, ColoredPatternsRunTheirCellOncePerInvocation) {
  InvocationPdf pdf;
  const QPDFObjectHandle pattern =
      Pattern(pdf, "/P0", "1 0 0 rg 0 0 1 1 re f", 1);

  const PageInterpretation page = pdf.Interpret(
      "/Pattern cs /P0 scn 0 0 5 5 re f 0 0 2 2 re f /Pattern CS /P0 SCN "
      "0 0 m 1 1 l S");

  EXPECT_TRUE(page.blockers.empty());
  EXPECT_EQ(Kinds(page), Codes({"page", "pattern"}));
  EXPECT_EQ(page.invocations[1].object_number, pattern.getObjectID());
  EXPECT_EQ(page.invocations[1].resource, "/P0");
  EXPECT_EQ(RawOrigin(page, page.invocations[1].caller_span), "f");
  ASSERT_EQ(page.color_ops.size(), 5);
  EXPECT_EQ(page.color_ops[1].family, "Pattern");
  EXPECT_EQ(page.color_ops[1].resource, "/P0");
  EXPECT_EQ(page.color_ops[2].invocation, 1);
  ASSERT_EQ(page.paints.size(), 4);
  EXPECT_EQ(page.paints[0].fill_source, 1);
  EXPECT_EQ(page.paints[1].invocation, 1);
  EXPECT_FALSE(page.paints[1].has_bbox);
  EXPECT_EQ(page.background.kind, "other");
}

TEST(InvocationTest, PatternInlineStencilIsBlocked) {
  InvocationPdf pdf;
  Pattern(pdf, "/P0", "1 0 0 rg 0 0 1 1 re f", 1);

  const PageInterpretation page =
      pdf.Interpret("/Pattern cs /P0 scn BI /W 1 /H 1 /IM true ID x EI");

  EXPECT_EQ(BlockerCodes(page), Codes({"UNSUPPORTED_PATTERN"}));
}

TEST(InvocationTest, UncoloredPatternsRunProtectedWithBaseComponents) {
  InvocationPdf pdf;
  Pattern(pdf, "/P1", "0 0 1 1 re f", 2);
  pdf.Category("/ColorSpace")
      .replaceKey("/Cs", pdf.Pdf().Parse("[/Pattern /DeviceRGB]"));

  const PageInterpretation page =
      pdf.Interpret("/Cs cs 1 0 0 /P1 scn 0 0 5 5 re f");

  EXPECT_TRUE(page.blockers.empty());
  EXPECT_EQ(Kinds(page), Codes({"page", "uncolored_pattern"}));
  ASSERT_EQ(page.color_ops.size(), 2);
  EXPECT_EQ(page.color_ops[1].operand_spans.size(), 4);
  EXPECT_EQ(page.paints.size(), 1);
}

TEST(InvocationTest, RejectsUnqualifiedPatternColors) {
  InvocationPdf pdf;
  Pattern(pdf, "/C", "0 0 1 1 re f", 1);
  Pattern(pdf, "/U", "0 0 1 1 re f", 2);
  Pattern(pdf, "/Bad", "", 3);
  pdf.Category("/Pattern")
      .replaceKey("/Sh",
                  pdf.Pdf().Parse("<< /PatternType 2 /Shading << >> >>"));
  pdf.Category("/Pattern")
      .replaceKey("/Dict",
                  pdf.Pdf().Parse("<< /PatternType 1 /PaintType 1 >>"));
  pdf.Category("/ColorSpace")
      .replaceKey("/Cs", pdf.Pdf().Parse("[/Pattern /DeviceGray]"));
  pdf.Category("/ColorSpace")
      .replaceKey("/Bad", pdf.Pdf().Parse("[/Pattern /DeviceGray 1]"));

  const PageInterpretation page = pdf.Interpret(
      "/Pattern cs /Gone scn /Dict scn /U scn /Bad scn 1 /C scn "
      "/C 1 scn /Cs cs /C scn 0.5 /C scn 0.5 /U scn 0 0 1 1 re f "
      "/Pattern cs 0 0 1 1 re f /Bad cs /Pattern cs /Sh scn 0 0 1 1 re f");

  EXPECT_EQ(BlockerCodes(page),
            Codes({"MISSING_RESOURCE", "INVALID_CONTENT", "INVALID_CONTENT",
                   "INVALID_CONTENT", "INVALID_CONTENT", "INVALID_CONTENT",
                   "INVALID_CONTENT", "INVALID_CONTENT", "INVALID_CONTENT",
                   "UNSUPPORTED_COLOR_SPACE", "UNSUPPORTED_SHADING"}));
}

TEST(InvocationTest, PatternsInsideGlyphsAndRecursivePatternsStop) {
  InvocationPdf pdf;
  const QPDFObjectHandle pattern =
      Pattern(pdf, "/P", "/Pattern cs /P scn 0 0 1 1 re f", 1);
  pattern.getDict()
      .getKey("/Resources")
      .replaceKey("/Pattern", pdf.Category("/Pattern"));
  pdf.Type3("/T", {{"/a", "0 0 d0 /Pattern cs /P scn 0 0 1 1 re f"}});

  const PageInterpretation page =
      pdf.Interpret("/Pattern cs /P scn 0 0 1 1 re f BT /T 1 Tf (a) Tj ET");

  EXPECT_EQ(BlockerCodes(page), Codes({"UNSUPPORTED_TYPE3_FONT"}));
  EXPECT_EQ(Kinds(page), Codes({"page", "pattern", "type3_glyph"}));
}

TEST(InvocationTest, RejectsSoftMasksInsideGlyphs) {
  InvocationPdf pdf;
  pdf.Type3("/T", {{"/a", "0 0 d0 /M gs"}});
  QPDFObjectHandle states = pdf.Category("/ExtGState");
  states.replaceKey("/M", pdf.Pdf().Parse("<< /SMask << /S /Alpha >> >>"));
  states.getKey("/M").getKey("/SMask").replaceKey(
      "/G", pdf.Pdf().Stream("", "<< /Subtype /Form >>"));

  EXPECT_EQ(BlockerCodes(pdf.Interpret("BT /T 1 Tf (a) Tj ET")),
            Codes({"UNSUPPORTED_TYPE3_FONT"}));
}

TEST(InvocationTest, RejectsSoftMaskInsideItsOwnGroup) {
  InvocationPdf pdf;
  const QPDFObjectHandle group =
      pdf.Pdf().Stream("/M gs", "<< /Subtype /Form >>");
  QPDFObjectHandle states = pdf.Category("/ExtGState");
  states.replaceKey("/M", pdf.Pdf().Parse("<< /SMask << /S /Alpha >> >>"));
  states.getKey("/M").getKey("/SMask").replaceKey("/G", group);

  const PageInterpretation page = pdf.Interpret("/M gs");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(page.invocations.size(), 2);
}

TEST(InvocationTest, LimitsFormDepthInvocationsTokensAndBytes) {
  InvocationPdf deep;
  QPDFObjectHandle caller =
      deep.Form("/F0", "/F1 Do", "<< /Resources << /XObject << >> >> >>");
  for (int level = 1; level <= 5; ++level) {
    const QPDFObjectHandle next = deep.Pdf().Stream(
        "/F" + std::to_string(level + 1) + " Do",
        "<< /Subtype /Form /Resources << /XObject << >> >> >>");
    caller.getDict()
        .getKey("/Resources")
        .getKey("/XObject")
        .replaceKey("/F" + std::to_string(level), next);
    caller = next;
  }
  EXPECT_THROW(
      {
        try {
          deep.Interpret("/F0 Do");
        } catch (const std::runtime_error& error) {
          EXPECT_STREQ(error.what(), "RESOURCE_LIMIT: Form nesting");
          throw;
        }
      },
      std::runtime_error);

  InvocationPdf wide;
  wide.Form("/Fm", "");
  std::string content;
  for (int index = 0; index < 16; ++index) content += "/Fm Do ";
  EXPECT_THROW(wide.Interpret(content), std::runtime_error);

  InterpretLimits limits = DefaultLimits();
  limits.max_tokens = 4;
  InvocationPdf tokens;
  tokens.Form("/Fm", "1 g");
  EXPECT_THROW(tokens.Interpret("/Fm Do", limits), std::runtime_error);
  InvocationPdf full;
  full.Form("/Fm", "1 g");
  EXPECT_THROW(full.Interpret("/Fm Do ", limits), std::runtime_error);

  limits = DefaultLimits();
  limits.max_decoded_bytes = 8;
  InvocationPdf bytes;
  bytes.Form("/Fm", "0 0 1 1 re f");
  EXPECT_THROW(bytes.Interpret("/Fm Do", limits), std::runtime_error);
}

TEST(InvocationTest, UncoloredGlyphsPaintWithTheTextColors) {
  InvocationPdf pdf;
  pdf.Category("/XObject")
      .replaceKey("/Mask", pdf.Pdf().Stream(
                               "x", "<< /Subtype /Image /ImageMask true >>"));
  pdf.Type3("/T", {{"/a", "1 0 0 0 1 1 d1 0 0 1 1 re f"},
                   {"/b", "1 0 0 0 1 1 d1 0 0 1 1 re S /Mask Do"},
                   {"/c", ""}});

  const PageInterpretation page = pdf.Interpret(
      "1 0 0 rg 0 0 1 RG BT /T 12 Tf (aa) Tj [(b) 10 (c)] TJ (a) ' "
      "1 2 (c) \" ET");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.invocations.size(), 4);
  EXPECT_EQ(page.invocations[1].kind, "type3_glyph");
  EXPECT_EQ(page.invocations[1].resource, "/a");
  EXPECT_EQ(RawOrigin(page, page.invocations[1].caller_span), "Tj");
  EXPECT_EQ(page.invocations[3].span_count, 0);
  ASSERT_EQ(page.paints.size(), 3);
  EXPECT_EQ(page.paints[0].kind, "type3_text");
  EXPECT_EQ(page.paints[0].render_mode, 0);
  EXPECT_TRUE(page.paints[0].uses_fill);
  EXPECT_FALSE(page.paints[0].uses_stroke);
  EXPECT_EQ(page.paints[0].fill_source, 0);
  EXPECT_EQ(page.paints[0].invocation, 0);
  EXPECT_TRUE(page.paints[1].uses_fill);
  EXPECT_TRUE(page.paints[1].uses_stroke);
  EXPECT_EQ(page.paints[1].stroke_source, 1);
  EXPECT_EQ(Raw(page, page.paints[1].start_span), "[");
  EXPECT_EQ(
      RawOrigin(page, static_cast<std::int64_t>(page.paints[2].operator_span)),
      "'");
}

TEST(InvocationTest, UncoloredGlyphsUseTheActiveTransferFunction) {
  InvocationPdf pdf;
  pdf.Category("/ExtGState")
      .replaceKey("/T0", pdf.Pdf().Parse("<< /TR << /FunctionType 2 >> >>"));
  pdf.Type3("/T", {{"/a", "1 0 0 0 1 1 d1 0 0 1 1 re f 0 0 1 1 re f"},
                   {"/b", "1 0 0 0 1 1 d1 0 0 1 1 re f"}});

  const PageInterpretation page =
      pdf.Interpret("q /T0 gs BT /T 12 Tf (ab) Tj ET Q BT /T 12 Tf (ab) Tj ET");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].kind, "type3_text");
  EXPECT_TRUE(page.paints[0].transfer_function);
  EXPECT_EQ(page.paints[1].kind, "type3_text");
  EXPECT_FALSE(page.paints[1].transfer_function);
}

TEST(InvocationTest, ColoredGlyphsKeepTheirOwnPaints) {
  InvocationPdf pdf;
  pdf.Type3("/T", {{"/a",
                    "1 0 d0 0 0 1 rg 0 0 1 1 re f 0 0 1 1 re B "
                    "0 0 1 1 re S /CS0 cs 0.5 sc 0 0 1 1 re f"}});
  pdf.Category("/ColorSpace")
      .replaceKey("/CS0", pdf.Pdf().Parse("/DeviceGray"));

  const PageInterpretation page =
      pdf.Interpret("0 1 0 RG BT /T 12 Tf (a) Tj (a) Tj ET");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.invocations.size(), 2);
  ASSERT_EQ(page.paints.size(), 5);
  EXPECT_EQ(page.paints[0].invocation, 1);
  EXPECT_EQ(page.paints[0].kind, "path_fill");
  EXPECT_EQ(page.color_ops[page.paints[0].fill_source].invocation, 1);
  EXPECT_EQ(page.paints[1].kind, "path_fill_stroke");
  EXPECT_EQ(page.paints[1].stroke_source, kInheritedColor);
  EXPECT_EQ(page.paints[2].kind, "path_fill");
  EXPECT_EQ(page.color_ops[page.paints[2].fill_source].op, "sc");
  EXPECT_EQ(page.paints[3].kind, "type3_text");
  EXPECT_FALSE(page.paints[3].uses_fill);
  EXPECT_TRUE(page.paints[3].uses_stroke);
  EXPECT_EQ(page.paints[3].stroke_source, 0);
  EXPECT_EQ(page.paints[4].kind, "type3_text");
}

TEST(InvocationTest, GlyphsUseFontResourcesBeforeCallerResources) {
  InvocationPdf pdf;
  QPDFObjectHandle font = pdf.Type3("/T", {{"/a", "0 0 d0 /CS0 cs"}});
  font.replaceKey("/Resources", pdf.Pdf().Parse("<< >>"));
  pdf.Category("/ColorSpace")
      .replaceKey("/CS0", pdf.Pdf().Parse("/DeviceGray"));

  EXPECT_EQ(BlockerCodes(pdf.Interpret("BT /T 1 Tf (a) Tj ET")),
            Codes({"MISSING_RESOURCE"}));
}

TEST(InvocationTest, RejectsUnqualifiedType3Use) {
  struct Case {
    std::string glyph;
    std::string content;
    Codes codes;
  };
  const std::vector<Case> cases = {
      {.glyph = "0 0 d0",
       .content = "1 Tr (a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 d0",
       .content = "(z) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 d0", .content = "(b) Tj", .codes = {"MISSING_RESOURCE"}},
      {.glyph = "0 0 d0", .content = "1 Tj", .codes = {"INVALID_CONTENT"}},
      {.glyph = "0 0 d0", .content = "(a) TJ", .codes = {"INVALID_CONTENT"}},
      {.glyph = "0 0 1 1 re f",
       .content = "(a) Tj",
       .codes = {"INVALID_CONTENT"}},
      {.glyph = "0 d0", .content = "(a) Tj", .codes = {"INVALID_CONTENT"}},
      {.glyph = "0 0 d0 0 0 d0",
       .content = "(a) Tj",
       .codes = {"INVALID_CONTENT"}},
      {.glyph = "0 0 0 0 1 1 d1 1 g",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 0 0 1 1 d1 /CS0 cs",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 0 0 1 1 d1 1 sc",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 0 0 1 1 d1 /Im Do",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 0 0 1 1 d1 BI /W 1 /H 1 /CS /G /BPC 8 ID x EI",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 0 0 1 1 d1 BI /W 8 /H 1 /IM true ID x EI",
       .content = "(a) Tj",
       .codes = {}},
      {.glyph = "0 0 d0 /Im Do", .content = "(a) Tj", .codes = {}},
      {.glyph = "0 0 d0 /Fm Do",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 d0 BT (a) Tj ET",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
      {.glyph = "0 0 d0 0.5 sc",
       .content = "(a) Tj",
       .codes = {"UNSUPPORTED_TYPE3_FONT"}},
  };
  for (const Case& test : cases) {
    InvocationPdf pdf;
    const QPDFObjectHandle font = pdf.Type3("/T", {{"/a", test.glyph}});
    font.getKey("/Encoding")
        .getKey("/Differences")
        .appendItem(QPDFObjectHandle::newName("/b"));
    pdf.Form("/Fm", "");
    pdf.Category("/XObject")
        .replaceKey("/Im", pdf.Pdf().Stream("x", "<< /Subtype /Image >>"));
    pdf.Category("/ColorSpace")
        .replaceKey("/CS0", pdf.Pdf().Parse("/DeviceGray"));

    const PageInterpretation page =
        pdf.Interpret("BT /T 1 Tf " + test.content + " ET");

    EXPECT_EQ(BlockerCodes(page), test.codes)
        << test.glyph << " | " << test.content;
  }
}

TEST(InvocationTest, GraphicsStateFontSelectsType3Glyphs) {
  InvocationPdf pdf;
  const QPDFObjectHandle font = pdf.Type3("/T", {{"/a", "0 0 d0"}});
  const QPDFObjectHandle state = pdf.Pdf().Parse("<< /Font [null 12] >>");
  state.getKey("/Font").setArrayItem(0, font);
  pdf.Category("/ExtGState").replaceKey("/G", state);

  const PageInterpretation page = pdf.Interpret("/G gs BT (a) Tj ET");

  EXPECT_TRUE(page.blockers.empty());
  EXPECT_EQ(page.invocations.size(), 2);
}

}  // namespace
}  // namespace nvert_native

namespace nvert_native {
namespace {

struct GroupSpaceCase {
  const char* space;
  // An ICCBased stream with this /N replaces the second array item, or 0.
  int icc_components;
  bool supported;
  bool subtractive;
};

class GroupSpaceTest : public ::testing::TestWithParam<GroupSpaceCase> {};

TEST_P(GroupSpaceTest, QualifiesTheGroupSpaceAndItsBlendModes) {
  const GroupSpaceCase& param = GetParam();
  InvocationPdf pdf;
  const QPDFObjectHandle form = pdf.Form(
      "/Fm", "/M gs",
      "<< /Resources << /ExtGState << /M << /BM /Multiply >> >> >> >>");
  QPDFObjectHandle space = pdf.Pdf().Parse(param.space);
  if (param.icc_components != 0) {
    space.setArrayItem(
        1, pdf.Pdf().Stream(
               "", "<< /N " + std::to_string(param.icc_components) + " >>"));
  }
  QPDFObjectHandle group = pdf.Pdf().Parse("<< /S /Transparency >>");
  group.replaceKey("/CS", space);
  form.getDict().replaceKey("/Group", group);

  const PageInterpretation page = pdf.Interpret("/Fm Do");

  Codes expected;
  if (!param.supported) expected.emplace_back("UNSUPPORTED_COLOR_SPACE");
  if (param.subtractive) expected.emplace_back("UNSUPPORTED_BLEND_MODE");
  EXPECT_EQ(BlockerCodes(page), expected) << param.space;
  EXPECT_EQ(page.blends.size(), param.subtractive ? 0U : 1U) << param.space;
}

INSTANTIATE_TEST_SUITE_P(
    Spaces, GroupSpaceTest,
    ::testing::Values(GroupSpaceCase{"/DeviceCMYK", 0, true, true},
                      GroupSpaceCase{"[/CalRGB << >>]", 0, true, false},
                      GroupSpaceCase{"[/CalGray << >>]", 0, true, false},
                      GroupSpaceCase{"[/CalRGB 1]", 0, false, false},
                      GroupSpaceCase{"[/Lab << >>]", 0, false, false},
                      GroupSpaceCase{"[/CalRGB]", 0, false, false},
                      GroupSpaceCase{"[/ICCBased 0]", 1, true, false},
                      GroupSpaceCase{"[/ICCBased 0]", 3, true, false},
                      GroupSpaceCase{"[/ICCBased 0]", 4, true, true},
                      GroupSpaceCase{"[/ICCBased 0]", 2, false, false},
                      GroupSpaceCase{"[/ICCBased 1]", 0, false, false},
                      GroupSpaceCase{"[/ICCBased << /N 3 >>]", 0, false, false},
                      GroupSpaceCase{"[/Other 0]", 3, false, false},
                      GroupSpaceCase{"[/ICCBased 0 0]", 0, false, false}));

TEST(InvocationTest, ICCBasedGroupsNeedAnIntegerComponentCount) {
  InvocationPdf pdf;
  const QPDFObjectHandle form = pdf.Form("/Fm", "");
  QPDFObjectHandle space = pdf.Pdf().Parse("[/ICCBased 0]");
  space.setArrayItem(1, pdf.Pdf().Stream("", "<< /N /Three >>"));
  QPDFObjectHandle group = pdf.Pdf().Parse("<< /S /Transparency >>");
  group.replaceKey("/CS", space);
  form.getDict().replaceKey("/Group", group);

  EXPECT_EQ(BlockerCodes(pdf.Interpret("/Fm Do")),
            Codes({"UNSUPPORTED_COLOR_SPACE"}));
}

TEST(InvocationTest, GroupsWithoutASpaceKeepTheEnclosingBlendingSpace) {
  InvocationPdf pdf;
  const QPDFObjectHandle inner =
      pdf.Pdf().Stream("/M gs",
                       "<< /Subtype /Form /Group << /S /Transparency "
                       ">> /Resources << /ExtGState << /M << /BM "
                       "/Screen >> >> >> >>");
  const QPDFObjectHandle outer = pdf.Form(
      "/Fm", "/In Do", "<< /Group << /S /Transparency /CS /DeviceCMYK >> >>");
  outer.getDict().replaceKey("/Resources",
                             pdf.Pdf().Parse("<< /XObject << >> >>"));
  outer.getDict()
      .getKey("/Resources")
      .getKey("/XObject")
      .replaceKey("/In", inner);

  EXPECT_EQ(BlockerCodes(pdf.Interpret("/Fm Do")),
            Codes({"UNSUPPORTED_BLEND_MODE"}));
}

TEST(InvocationTest, SoftMaskBlendModesRecordTheProtectedRole) {
  InvocationPdf pdf;
  const QPDFObjectHandle group = pdf.Pdf().Stream(
      "/B gs 0 g 0 0 1 1 re f",
      "<< /Subtype /Form /Resources << /ExtGState << /B << /BM /Darken >> >> "
      ">> >>");
  QPDFObjectHandle states = pdf.Category("/ExtGState");
  states.replaceKey("/M", pdf.Pdf().Parse("<< /SMask << /S /Luminosity >> >>"));
  states.getKey("/M").getKey("/SMask").replaceKey("/G", group);
  states.replaceKey("/D", pdf.Pdf().Parse("<< /BM /Difference >>"));

  const PageInterpretation page = pdf.Interpret("/M gs");

  EXPECT_EQ(BlockerCodes(page), Codes{});
  ASSERT_EQ(page.blends.size(), 1);
  EXPECT_TRUE(page.blends[0].protected_role);
  EXPECT_EQ(page.blends[0].modes, Codes({"/Darken"}));
}

}  // namespace
}  // namespace nvert_native
