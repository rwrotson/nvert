// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/color.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <lcms2.h>

namespace nvert_native {
namespace {

using Colors = std::vector<std::vector<double>>;

constexpr double kPrecision = 1e-5;
// A saved sRGB profile stores its colorants and curve parameters as
// s15Fixed16 numbers, so it differs slightly from the built-in screen sRGB.
constexpr double kSavedSrgbPrecision = 5e-4;

std::string Save(cmsHPROFILE profile) {
  cmsUInt32Number size = 0;
  cmsSaveProfileToMem(profile, nullptr, &size);
  std::string data(size, '\0');
  cmsSaveProfileToMem(profile, data.data(), &size);
  cmsCloseProfile(profile);
  return data;
}

std::string SrgbProfile() { return Save(cmsCreate_sRGBProfile()); }

std::string GammaGrayProfile(double gamma) {
  cmsToneCurve* curve = cmsBuildGamma(nullptr, gamma);
  const std::string data = Save(cmsCreateGrayProfile(cmsD50_xyY(), curve));
  cmsFreeToneCurve(curve);
  return data;
}

// An RGB profile with the given primaries, a D65 white point, and one gamma.
std::string RgbProfile(const cmsCIExyYTRIPLE& primaries, double gamma) {
  cmsCIExyY white;
  cmsWhitePointFromTemp(&white, 6504);
  cmsToneCurve* curve = cmsBuildGamma(nullptr, gamma);
  std::array<cmsToneCurve*, 3> curves = {curve, curve, curve};
  const std::string data =
      Save(cmsCreateRGBProfile(&white, &primaries, curves.data()));
  cmsFreeToneCurve(curve);
  return data;
}

double SrgbEncode(double linear) {
  return linear <= 0.0031308 ? 12.92 * linear
                             : (1.055 * std::pow(linear, 1.0 / 2.4)) - 0.055;
}

void ExpectNear(const Colors& actual, const Colors& expected,
                double precision = kPrecision) {
  ASSERT_EQ(actual.size(), expected.size());
  for (std::size_t i = 0; i < actual.size(); ++i) {
    ASSERT_EQ(actual[i].size(), expected[i].size());
    for (std::size_t j = 0; j < actual[i].size(); ++j) {
      EXPECT_NEAR(actual[i][j], expected[i][j], precision) << i << "," << j;
    }
  }
}

void ExpectRejected(const std::string& profile, std::size_t channels,
                    const std::string& message) {
  try {
    ConvertProfileColors(profile, channels, ColorDirection::kToScreen,
                         {{0.5, 0.5, 0.5}});
    FAIL() << "expected rejection";
  } catch (const std::runtime_error& error) {
    EXPECT_EQ(std::string(error.what()), message);
  }
}

TEST(ColorTest, SrgbProfileIsTheScreenSpace) {
  const Colors colors = {{0.0, 0.0, 0.0}, {1.0, 1.0, 1.0}, {0.2, 0.5, 0.8}};

  ExpectNear(
      ConvertProfileColors(SrgbProfile(), 3, ColorDirection::kToScreen, colors),
      colors, kSavedSrgbPrecision);
  ExpectNear(ConvertProfileColors(SrgbProfile(), 3, ColorDirection::kFromScreen,
                                  colors),
             colors, kSavedSrgbPrecision);
}

TEST(ColorTest, GrayGammaMapsThroughLuminance) {
  const double expected = SrgbEncode(std::pow(0.5, 2.2));

  const Colors screen = ConvertProfileColors(
      GammaGrayProfile(2.2), 1, ColorDirection::kToScreen, {{0.5}, {0}, {1}});

  ExpectNear(screen, {{expected}, {0.0}, {1.0}});
  ExpectNear(ConvertProfileColors(GammaGrayProfile(2.2), 1,
                                  ColorDirection::kFromScreen, {{expected}}),
             {{0.5}});
}

TEST(ColorTest, ProfileColorsAreClampedBeforeConversion) {
  ExpectNear(ConvertProfileColors(SrgbProfile(), 3, ColorDirection::kToScreen,
                                  {{1.5, -0.25, 0.5}}),
             ConvertProfileColors(SrgbProfile(), 3, ColorDirection::kToScreen,
                                  {{1.0, 0.0, 0.5}}));
}

TEST(ColorTest, ScreenColorsOutsideTheGamutLeaveTheUnitRange) {
  // Primaries well inside the sRGB gamut.
  constexpr cmsCIExyYTRIPLE kNarrowPrimaries = {
      {0.45, 0.33, 1.0}, {0.32, 0.45, 1.0}, {0.25, 0.22, 1.0}};
  const Colors profile =
      ConvertProfileColors(RgbProfile(kNarrowPrimaries, 1.8), 3,
                           ColorDirection::kFromScreen, {{1.0, 0.0, 0.0}});

  ASSERT_EQ(profile.size(), 1);
  EXPECT_TRUE(profile[0][0] > 1.0 || profile[0][1] < 0.0 ||
              profile[0][2] < 0.0);
}

TEST(ColorTest, RoundTripThroughANonSrgbProfile) {
  const std::string profile = RgbProfile(
      {{0.625, 0.34, 1.0}, {0.28, 0.595, 1.0}, {0.155, 0.07, 1.0}}, 1.8);
  const Colors colors = {{0.25, 0.5, 0.75}};

  const Colors screen =
      ConvertProfileColors(profile, 3, ColorDirection::kToScreen, colors);

  ExpectNear(
      ConvertProfileColors(profile, 3, ColorDirection::kFromScreen, screen),
      colors);
}

TEST(ColorTest, EmptyValuesReturnNoColors) {
  EXPECT_TRUE(
      ConvertProfileColors(SrgbProfile(), 3, ColorDirection::kToScreen, {})
          .empty());
}

TEST(ColorTest, RejectsOversizedProfiles) {
  ExpectRejected(std::string(kMaxProfileBytes + 1, '\0'), 3,
                 "RESOURCE_LIMIT: ICC profile exceeds byte limit");
}

TEST(ColorTest, RejectsInvalidProfiles) {
  ExpectRejected("not a profile", 3,
                 "UNSUPPORTED_COLOR_SPACE: invalid ICC profile");
}

TEST(ColorTest, RejectsAProfileOfAnotherChannelCount) {
  ExpectRejected(GammaGrayProfile(2.2), 3,
                 "UNSUPPORTED_COLOR_SPACE: ICC profile color space differs "
                 "from /N");
}

TEST(ColorTest, RejectsAbstractProfiles) {
  cmsHPROFILE profile = cmsCreate_sRGBProfile();
  cmsSetDeviceClass(profile, cmsSigAbstractClass);

  ExpectRejected(Save(profile), 3,
                 "UNSUPPORTED_COLOR_SPACE: unsupported ICC profile class");
}

TEST(ColorTest, RejectsProfilesWithLutTags) {
  cmsHPROFILE profile = cmsCreate_sRGBProfile();
  cmsPipeline* pipeline = cmsPipelineAlloc(nullptr, 3, 3);
  cmsWriteTag(profile, cmsSigAToB0Tag, pipeline);
  cmsPipelineFree(pipeline);

  ExpectRejected(
      Save(profile), 3,
      "UNSUPPORTED_COLOR_SPACE: ICC profile has LUT-based transforms");
}

TEST(ColorTest, RejectsProfilesWithoutMatrixAndCurves) {
  cmsHPROFILE profile = cmsCreateProfilePlaceholder(nullptr);
  cmsSetDeviceClass(profile, cmsSigDisplayClass);
  cmsSetColorSpace(profile, cmsSigRgbData);
  cmsSetPCS(profile, cmsSigXYZData);

  ExpectRejected(Save(profile), 3,
                 "UNSUPPORTED_COLOR_SPACE: ICC profile is not matrix/TRC");
}

TEST(ColorTest, RejectsProfilesWhoseTransformCannotBeBuilt) {
  // Zero colorants make the matrix singular, so it has no inverse.
  cmsHPROFILE singular = cmsCreate_sRGBProfile();
  const cmsCIEXYZ zero = {0.0, 0.0, 0.0};
  for (const cmsTagSignature tag :
       {cmsSigRedColorantTag, cmsSigGreenColorantTag, cmsSigBlueColorantTag}) {
    cmsWriteTag(singular, tag, &zero);
  }
  const std::string profile = Save(singular);

  try {
    ConvertProfileColors(profile, 3, ColorDirection::kFromScreen,
                         {{0.5, 0.5, 0.5}});
    FAIL() << "expected rejection";
  } catch (const std::runtime_error& error) {
    EXPECT_EQ(std::string(error.what()),
              "UNSUPPORTED_COLOR_SPACE: cannot build a color transform");
  }
}

TEST(ColorTest, RejectsInvalidArguments) {
  const std::string profile = SrgbProfile();
  const double nan = std::numeric_limits<double>::quiet_NaN();

  EXPECT_THROW(ConvertProfileColors(profile, 2, ColorDirection::kToScreen, {}),
               std::invalid_argument);
  EXPECT_THROW(
      ConvertProfileColors(profile, 3, ColorDirection::kToScreen, {{0.5}}),
      std::invalid_argument);
  EXPECT_THROW(ConvertProfileColors(profile, 3, ColorDirection::kToScreen,
                                    {{0.5, nan, 0.5}}),
               std::invalid_argument);
  EXPECT_THROW(ConvertProfileColors(profile, 3, ColorDirection::kFromScreen,
                                    {{0.5, 1.5, 0.5}}),
               std::invalid_argument);
  EXPECT_THROW(ConvertProfileColors(profile, 3, ColorDirection::kFromScreen,
                                    {{0.5, -0.5, 0.5}}),
               std::invalid_argument);
}

// Samples an RGB to Lab or Lab to RGB transform for a CMYK CLUT whose screen
// color is R = (1 - C)(1 - K), and likewise for G and B.
// The Little CMS sampler callback type takes C arrays.
// NOLINTNEXTLINE(modernize-avoid-c-arrays)
cmsInt32Number CmykToLab(const cmsUInt16Number in[], cmsUInt16Number out[],
                         void* cargo) {
  const double k = 1.0 - (in[3] / 65535.0);
  const std::array<double, 3> rgb = {(1.0 - (in[0] / 65535.0)) * k,
                                     (1.0 - (in[1] / 65535.0)) * k,
                                     (1.0 - (in[2] / 65535.0)) * k};
  cmsCIELab lab;
  cmsDoTransform(cargo, rgb.data(), &lab, 1);
  cmsFloat2LabEncoded(out, &lab);
  return 1;
}

// The Little CMS sampler callback type takes C arrays.
// NOLINTNEXTLINE(modernize-avoid-c-arrays)
cmsInt32Number LabToCmyk(const cmsUInt16Number in[], cmsUInt16Number out[],
                         void* cargo) {
  cmsCIELab lab;
  cmsLabEncoded2Float(&lab, in);
  std::array<double, 3> rgb{};
  cmsDoTransform(cargo, &lab, rgb.data(), 1);
  for (std::size_t index = 0; index < 3; ++index) {
    out[index] = static_cast<cmsUInt16Number>(
        std::lround(65535.0 * (1.0 - std::clamp(rgb.at(index), 0.0, 1.0))));
  }
  out[3] = 0;
  return 1;
}

std::string CmykProfile() {
  cmsHPROFILE srgb = cmsCreate_sRGBProfile();
  cmsHPROFILE lab = cmsCreateLab4Profile(nullptr);
  cmsHTRANSFORM to_lab = cmsCreateTransform(
      srgb, TYPE_RGB_DBL, lab, TYPE_Lab_DBL, INTENT_RELATIVE_COLORIMETRIC, 0);
  cmsHTRANSFORM to_rgb = cmsCreateTransform(
      lab, TYPE_Lab_DBL, srgb, TYPE_RGB_DBL, INTENT_RELATIVE_COLORIMETRIC, 0);
  cmsHPROFILE profile = cmsCreateProfilePlaceholder(nullptr);
  // Version 2 stores CLUT-only pipelines as lut16; version 4 needs curves.
  cmsSetProfileVersion(profile, 2.1);
  cmsSetDeviceClass(profile, cmsSigOutputClass);
  cmsSetColorSpace(profile, cmsSigCmykData);
  cmsSetPCS(profile, cmsSigLabData);
  cmsWriteTag(profile, cmsSigMediaWhitePointTag, cmsD50_XYZ());
  cmsPipeline* forward = cmsPipelineAlloc(nullptr, 4, 3);
  cmsStage* forward_lut = cmsStageAllocCLut16bit(nullptr, 9, 4, 3, nullptr);
  cmsStageSampleCLut16bit(forward_lut, CmykToLab, to_lab, 0);
  cmsPipelineInsertStage(forward, cmsAT_BEGIN, forward_lut);
  cmsPipeline* inverse = cmsPipelineAlloc(nullptr, 3, 4);
  cmsStage* inverse_lut = cmsStageAllocCLut16bit(nullptr, 17, 3, 4, nullptr);
  cmsStageSampleCLut16bit(inverse_lut, LabToCmyk, to_rgb, 0);
  cmsPipelineInsertStage(inverse, cmsAT_BEGIN, inverse_lut);
  cmsWriteTag(profile, cmsSigAToB0Tag, forward);
  cmsWriteTag(profile, cmsSigBToA0Tag, inverse);
  cmsPipelineFree(forward);
  cmsPipelineFree(inverse);
  cmsDeleteTransform(to_lab);
  cmsDeleteTransform(to_rgb);
  cmsCloseProfile(lab);
  cmsCloseProfile(srgb);
  return Save(profile);
}

TEST(ColorTest, CmykProfilesConvertThroughTheirLuts) {
  const std::string profile = CmykProfile();

  const Colors screen = ConvertProfileColors(
      profile, 4, ColorDirection::kToScreen,
      {{0.0, 0.0, 0.0, 0.0}, {0.0, 0.0, 0.0, 1.0}, {0.0, 1.0, 1.0, 0.0}});

  // The coarse test LUTs interpolate Lab, so colors are approximate.
  ExpectNear(screen, {{1.0, 1.0, 1.0}, {0.0, 0.0, 0.0}, {1.0, 0.0, 0.0}}, 0.1);
  const Colors cmyk =
      ConvertProfileColors(profile, 4, ColorDirection::kFromScreen,
                           {{1.0, 1.0, 1.0}, {1.0, 0.0, 0.0}});
  ExpectNear(cmyk, {{0.0, 0.0, 0.0, 0.0}, {0.0, 1.0, 1.0, 0.0}}, 0.1);
  EXPECT_EQ(ScreenChannels({.kind = SpaceKind::kIcc, .channels = 4}), 3);
}

constexpr std::array<double, 3> kD65 = {0.95047, 1.0, 1.08883};

SpaceSpec CalRgb(double gamma) {
  // Linear sRGB primaries in D65 XYZ, in PDF CalRGB order.
  static constexpr std::array<double, 9> kSrgbMatrix = {
      0.4124, 0.2126, 0.0193, 0.3576, 0.7152, 0.1192, 0.1805, 0.0722, 0.9505};
  return {.kind = SpaceKind::kCalRgb,
          .white = kD65,
          .gamma = {gamma, gamma, gamma},
          .matrix = kSrgbMatrix};
}

TEST(ColorTest, CalRgbWithSrgbPrimariesMatchesLinearSrgb) {
  const Colors screen =
      ConvertSpaceColors(CalRgb(1.0), ColorDirection::kToScreen,
                         {{1.0, 1.0, 1.0}, {0.5, 0.5, 0.5}, {0.0, 0.0, 0.0}});

  const double half = SrgbEncode(0.5);
  ExpectNear(screen, {{1.0, 1.0, 1.0}, {half, half, half}, {0.0, 0.0, 0.0}},
             kSavedSrgbPrecision);
}

TEST(ColorTest, CalRgbRoundTrips) {
  const Colors colors = {{0.2, 0.5, 0.7}};
  const Colors screen =
      ConvertSpaceColors(CalRgb(1.8), ColorDirection::kToScreen, colors);

  ExpectNear(
      ConvertSpaceColors(CalRgb(1.8), ColorDirection::kFromScreen, screen),
      colors);
  EXPECT_EQ(SourceChannels(CalRgb(1.8)), 3);
  EXPECT_EQ(ScreenChannels(CalRgb(1.8)), 3);
}

TEST(ColorTest, CalGrayMapsLuminanceToScreenGray) {
  const SpaceSpec gray = {
      .kind = SpaceKind::kCalGray, .white = kD65, .gamma = {1.0, 1.0, 1.0}};

  const Colors screen =
      ConvertSpaceColors(gray, ColorDirection::kToScreen, {{0.5}});

  ExpectNear(screen, {{SrgbEncode(0.5)}});
  ExpectNear(ConvertSpaceColors(gray, ColorDirection::kFromScreen, screen),
             {{0.5}});
  EXPECT_EQ(SourceChannels(gray), 1);
}

TEST(ColorTest, LabConvertsThroughItsWhitePoint) {
  const SpaceSpec lab = {.kind = SpaceKind::kLab, .white = kD65};

  const Colors screen = ConvertSpaceColors(
      lab, ColorDirection::kToScreen,
      {{100.0, 0.0, 0.0}, {0.0, 0.0, 0.0}, {50.0, 20.0, -30.0}});

  ExpectNear({screen[0], screen[1]}, {{1.0, 1.0, 1.0}, {0.0, 0.0, 0.0}},
             kSavedSrgbPrecision);
  const Colors lab_colors =
      ConvertSpaceColors(lab, ColorDirection::kFromScreen, {screen[2]});
  ASSERT_EQ(lab_colors.size(), 1);
  EXPECT_NEAR(lab_colors[0][0], 50.0, 1e-3);
  EXPECT_NEAR(lab_colors[0][1], 20.0, 1e-3);
  EXPECT_NEAR(lab_colors[0][2], -30.0, 1e-3);
}

TEST(ColorTest, LabColorsAreClampedToTheirRange) {
  const SpaceSpec lab = {
      .kind = SpaceKind::kLab, .white = kD65, .range = {-10, 10, -10, 10}};

  ExpectNear(ConvertSpaceColors(lab, ColorDirection::kToScreen,
                                {{150.0, 50.0, -50.0}}),
             ConvertSpaceColors(lab, ColorDirection::kToScreen,
                                {{100.0, 10.0, -10.0}}));
}

void ExpectSpaceRejected(const SpaceSpec& spec, const std::string& message) {
  try {
    ConvertSpaceColors(spec, ColorDirection::kToScreen, {});
    FAIL() << "expected rejection";
  } catch (const std::runtime_error& error) {
    EXPECT_EQ(std::string(error.what()), message);
  }
}

TEST(ColorTest, RejectsInvalidCieParameters) {
  const double nan = std::numeric_limits<double>::quiet_NaN();
  const std::string white = "UNSUPPORTED_COLOR_SPACE: invalid white point";
  for (const std::array<double, 3>& point :
       {std::array<double, 3>{0.95, 0.9, 1.08},
        {0.0, 1.0, 1.08},
        {0.95, 1.0, -1.0},
        {nan, 1.0, 1.0}}) {
    ExpectSpaceRejected({.kind = SpaceKind::kLab, .white = point}, white);
    ExpectSpaceRejected({.kind = SpaceKind::kCalGray, .white = point}, white);
    SpaceSpec rgb = CalRgb(1.0);
    rgb.white = point;
    ExpectSpaceRejected(rgb, white);
  }
  for (const double gamma : {0.0, -1.0, nan}) {
    ExpectSpaceRejected(CalRgb(gamma),
                        "UNSUPPORTED_COLOR_SPACE: invalid gamma");
  }
  SpaceSpec matrix = CalRgb(1.0);
  matrix.matrix[4] = nan;
  ExpectSpaceRejected(matrix, "UNSUPPORTED_COLOR_SPACE: invalid CalRGB matrix");
  for (const std::array<double, 4>& range :
       {std::array<double, 4>{10, -10, 0, 1},
        {0, 1, 10, -10},
        {0, nan, 0, 1}}) {
    ExpectSpaceRejected(
        {.kind = SpaceKind::kLab, .white = kD65, .range = range},
        "UNSUPPORTED_COLOR_SPACE: invalid Lab range");
  }
}

}  // namespace
}  // namespace nvert_native
