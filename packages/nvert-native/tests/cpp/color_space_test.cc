// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <cstddef>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include <gtest/gtest.h>
#include <qpdf/QPDFObjectHandle.hh>

#include "nvert_native/interpret.h"
#include "tests/cpp/test_pdf.h"

namespace nvert_native {
namespace {

using ::nvert_native::testing::BlockerCodes;
using ::nvert_native::testing::TestPdf;

using Codes = std::vector<std::string>;

// Interprets content whose resources name /Cs ICCBased with the given profile
// stream dictionary, or the given space array when space is not empty.
PageInterpretation InterpretIcc(const std::string& content,
                                const std::string& profile = "<< /N 3 >>",
                                const std::string& space = "") {
  TestPdf pdf;
  const QPDFObjectHandle stream = pdf.Stream("icc", profile);
  const std::string reference = std::to_string(stream.getObjectID()) + " 0 R";
  const std::string array =
      space.empty() ? "[/ICCBased " + reference + "]" : space;
  pdf.AddPage({content}, pdf.Parse("<< /ColorSpace << /Cs " + array +
                                   " >> /ExtGState << /Abs << /RI "
                                   "/AbsoluteColorimetric >> /Rel << /RI "
                                   "/RelativeColorimetric >> >> >>"));
  return pdf.Interpret();
}

TEST(ColorSpaceTest, IccSpacesRecordTheirProfile) {
  const PageInterpretation page =
      InterpretIcc("/Cs cs 0.2 0.4 0.6 sc 0 0 1 1 re f 1 g 0 0 1 1 re f");

  EXPECT_TRUE(page.blockers.empty());
  ASSERT_EQ(page.color_ops.size(), 3);
  const ColorOp& space = page.color_ops[0];
  const ColorOp& components = page.color_ops[1];
  EXPECT_EQ(space.family, "ICCBased");
  EXPECT_EQ(components.family, "ICCBased");
  EXPECT_GT(space.profile_object, 0);
  EXPECT_EQ(space.profile_generation, 0);
  EXPECT_EQ(components.profile_object, space.profile_object);
  EXPECT_EQ(components.operand_spans.size(), 3);
  EXPECT_EQ(page.color_ops[2].profile_object, 0);
  ASSERT_EQ(page.paints.size(), 2);
  EXPECT_EQ(page.paints[0].fill_source, 1);
}

TEST(ColorSpaceTest, GrayIccSpacesTakeOneComponent) {
  const PageInterpretation page = InterpretIcc(
      "/Cs CS 0.5 SC 0 0 m 1 1 l S /Cs cs 0.5 0.5 sc", "<< /N 1 >>");

  EXPECT_EQ(BlockerCodes(page), Codes({"INVALID_CONTENT"}));
  EXPECT_EQ(page.color_ops[1].operand_spans.size(), 1);
}

TEST(ColorSpaceTest, ExplicitDefaultRangeIsAccepted) {
  EXPECT_TRUE(
      InterpretIcc("/Cs cs", "<< /N 1 /Range [0 1.0] >>").blockers.empty());
}

TEST(ColorSpaceTest, RejectsUnqualifiedIccSpaces) {
  for (const std::string& profile :
       {"<< /N 2 >>", "<< /N /Three >>", "<< >>", "<< /N 1 /Range [0 2] >>",
        "<< /N 1 /Range [0 1 0 1] >>", "<< /N 1 /Range [0 /One] >>",
        "<< /N 1 /Range 1 >>", "<< /N 1 /Range [-0.5 1] >>"}) {
    EXPECT_EQ(BlockerCodes(InterpretIcc("/Cs cs", profile)),
              Codes({"UNSUPPORTED_COLOR_SPACE"}))
        << profile;
  }
  for (const std::string& space :
       {"[/ICCBased]", "[/ICCBased << /N 3 >>]", "[/ICCBased 1 2]"}) {
    EXPECT_EQ(BlockerCodes(InterpretIcc("/Cs cs", "<< /N 3 >>", space)),
              Codes({"UNSUPPORTED_COLOR_SPACE"}))
        << space;
  }
}

TEST(ColorSpaceTest, PaintsRecordTheRenderingIntent) {
  const PageInterpretation page = InterpretIcc(
      "0 0 1 1 re f /AbsoluteColorimetric ri 0 0 1 1 re f q /Abs gs "
      "0 0 1 1 re f Q 0 0 1 1 re f /Perceptual ri 0 0 1 1 re f /Rel gs "
      "0 0 1 1 re f /Saturation ri 1 ri 0 0 1 1 re f /Unknown ri "
      "0 0 1 1 re f");

  EXPECT_TRUE(page.blockers.empty());
  std::vector<std::string> intents;
  intents.reserve(page.paints.size());
  for (const PaintUse& paint : page.paints) intents.push_back(paint.intent);
  EXPECT_EQ(intents, Codes({"RelativeColorimetric", "AbsoluteColorimetric",
                            "AbsoluteColorimetric", "AbsoluteColorimetric",
                            "Perceptual", "RelativeColorimetric", "Saturation",
                            "RelativeColorimetric"}));
}

TEST(ColorSpaceTest, TransferFunctionsFollowTheGraphicsState) {
  TestPdf pdf;
  pdf.AddPage(
      {"/L gs 0 0 1 1 re f q /D gs 0 0 1 1 re f Q "
       "/N gs 0 0 1 1 re f /I gs 0 0 1 1 re f /T gs 0 0 1 1 re f"},
      pdf.Parse("<< /ExtGState << /L << /TR << /FunctionType 2 >> >> "
                "/D << /TR << /FunctionType 2 >> /TR2 /Default >> "
                "/N << /TR2 null >> /I << /TR /Identity >> "
                "/T << /TR /Identity /TR2 << /FunctionType 2 >> >> >> >>"));
  const PageInterpretation page = pdf.Interpret();
  EXPECT_TRUE(page.blockers.empty());
  std::vector<bool> transfers;
  transfers.reserve(page.paints.size());
  for (const PaintUse& paint : page.paints) {
    transfers.push_back(paint.transfer_function);
  }
  EXPECT_EQ(transfers, (std::vector<bool>{true, false, true, false, true}));
}

// Interprets "/Cs cs" plus content under /Cs set to the given space.
PageInterpretation InterpretSpace(const std::string& space,
                                  const std::string& content = "") {
  TestPdf pdf;
  const QPDFObjectHandle stream = pdf.Stream("icc", "<< /N 3 >>");
  const QPDFObjectHandle lookup = pdf.Stream("abc");
  const QPDFObjectHandle tint = pdf.Stream("{ }", "<< /FunctionType 4 >>");
  std::string text = space;
  for (const auto& [token, object] : {std::pair{std::string("@ICC"), stream},
                                      {"@LOOKUP", lookup},
                                      {"@TINT", tint}}) {
    const std::string reference = std::to_string(object.getObjectID()) + " 0 R";
    for (std::size_t at = text.find(token); at != std::string::npos;
         at = text.find(token)) {
      text.replace(at, token.size(), reference);
    }
  }
  pdf.AddPage({"/Cs cs " + content},
              pdf.Parse("<< /ColorSpace << /Cs " + text + " >> >>"));
  return pdf.Interpret();
}

TEST(ColorSpaceTest, SpecialAndCieSpacesReportTheirFamilies) {
  const std::vector<std::tuple<std::string, std::string, std::size_t>> cases = {
      {"[/CalGray << /WhitePoint [1 1 1] >>]", "CalGray", 1},
      {"[/CalRGB << >>]", "CalRGB", 3},
      {"[/Lab << >>]", "Lab", 3},
      {"[/Indexed /DeviceRGB 1 <000000ffffff>]", "Indexed", 1},
      {"[/Indexed [/ICCBased @ICC] 0 @LOOKUP]", "Indexed", 1},
      {"[/Indexed [/CalRGB << >>] 255 @LOOKUP]", "Indexed", 1},
      {"[/Separation /Spot /DeviceGray << /FunctionType 2 >>]", "Separation",
       1},
      {"[/Separation /Spot [/Lab << >>] @TINT]", "Separation", 1},
      {"[/DeviceN [/A /B] /DeviceRGB @TINT]", "DeviceN", 2},
      {"[/DeviceN [/A /B /C] [/DeviceRGB] @TINT << >>]", "DeviceN", 3}};
  for (const auto& [space, family, components] : cases) {
    std::string values;
    for (std::size_t index = 0; index < components; ++index) values += "0 ";
    const PageInterpretation page = InterpretSpace(space, values + "sc");
    EXPECT_TRUE(page.blockers.empty()) << space;
    ASSERT_EQ(page.color_ops.size(), 2) << space;
    EXPECT_EQ(page.color_ops[0].family, family) << space;
    EXPECT_EQ(page.color_ops[1].operand_spans.size(), components) << space;
    EXPECT_EQ(page.color_ops[0].profile_object, 0) << space;
  }
}

TEST(ColorSpaceTest, SpecialSpacesAcceptCmykBases) {
  EXPECT_TRUE(
      InterpretSpace("[/Indexed /DeviceCMYK 0 <00000000>]").blockers.empty());
  EXPECT_TRUE(
      InterpretSpace("[/Separation /Spot /DeviceCMYK << /FunctionType 2 >>]")
          .blockers.empty());
  EXPECT_TRUE(InterpretIcc("/Cs cs 0 0 0 1 sc", "<< /N 4 >>").blockers.empty());
}

TEST(ColorSpaceTest, RejectsUnqualifiedSpecialSpaces) {
  for (const std::string& space : {
           "[/CalGray]",
           "[/CalRGB 1]",
           "[/Lab << >> 1]",
           "[/Indexed /DeviceRGB 1]",
           "[/Indexed /DeviceRGB 256 <00>]",
           "[/Indexed /DeviceRGB -1 <00>]",
           "[/Indexed /DeviceRGB /One <00>]",
           "[/Indexed /DeviceRGB 1 1]",
           "[/Indexed /Pattern 1 <00>]",
           "[/Indexed /Unknown 1 <00>]",
           "[/Indexed [/Indexed /DeviceRGB 1 <00>] 1 <00>]",
           "[/Indexed [] 1 <00>]",
           "[/Indexed [1] 1 <00>]",
           "[/Indexed [/DeviceRGB /DeviceRGB] 1 <00>]",
           "[/Indexed [/Pattern] 1 <00>]",
           "[/Separation /Spot /DeviceGray]",
           "[/Separation /Spot /DeviceGray << >> << >>]",
           "[/Separation (Spot) /DeviceGray << >>]",
           "[/Separation /Spot /DeviceGray 1]",
           "[/Separation /Spot [/Indexed /DeviceRGB 1 <00>] << >>]",
           "[/DeviceN [] /DeviceGray << >>]",
           "[/DeviceN /A /DeviceGray << >>]",
           "[/DeviceN [/A 1] /DeviceGray << >>]",
           "[/DeviceN [/A] /DeviceGray << >> << >> 1]",
       }) {
    EXPECT_EQ(BlockerCodes(InterpretSpace(space)),
              Codes({"UNSUPPORTED_COLOR_SPACE"}))
        << space;
  }
  std::string many = "[/DeviceN [";
  for (int index = 0; index < 33; ++index) many += "/C ";
  EXPECT_EQ(BlockerCodes(InterpretSpace(many + "] /DeviceGray << >>]")),
            Codes({"UNSUPPORTED_COLOR_SPACE"}));
}

TEST(ColorSpaceTest, PaintsRecordOverprint) {
  TestPdf pdf;
  pdf.AddPage({"/Both gs 0 0 1 1 re B /Fill gs 0 0 1 1 re B /None gs "
               "0 0 1 1 re B /Bad gs 0 0 1 1 re B q /Stroke gs Q 0 0 1 1 re B"},
              pdf.Parse("<< /ExtGState << /Both << /OP true >> /Fill << /OP "
                        "false /op true >> /None << /OP false >> /Bad << /OP 1 "
                        "/op 1 >> /Stroke << /OP true /op false >> >> >>"));

  const PageInterpretation page = pdf.Interpret();

  std::vector<std::pair<bool, bool>> flags;
  flags.reserve(page.paints.size());
  for (const PaintUse& paint : page.paints) {
    flags.emplace_back(paint.fill_overprint, paint.stroke_overprint);
  }
  EXPECT_EQ(flags, (std::vector<std::pair<bool, bool>>{{true, true},
                                                       {true, false},
                                                       {false, false},
                                                       {false, false},
                                                       {false, false}}));
}

}  // namespace
}  // namespace nvert_native
