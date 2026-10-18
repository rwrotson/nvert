// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/color.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <memory>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

#include <lcms2.h>

namespace nvert_native {
namespace {

struct ContextDeleter {
  void operator()(cmsContext context) const { cmsDeleteContext(context); }
};
struct ProfileDeleter {
  void operator()(void* profile) const { cmsCloseProfile(profile); }
};
struct TransformDeleter {
  void operator()(void* transform) const { cmsDeleteTransform(transform); }
};
struct CurveDeleter {
  void operator()(cmsToneCurve* curve) const { cmsFreeToneCurve(curve); }
};

using ContextHandle = std::remove_pointer_t<cmsContext>;
using Context = std::unique_ptr<ContextHandle, ContextDeleter>;
using Profile = std::unique_ptr<void, ProfileDeleter>;
using Transform = std::unique_ptr<void, TransformDeleter>;
using Curve = std::unique_ptr<cmsToneCurve, CurveDeleter>;

constexpr cmsUInt32Number kFlags = cmsFLAGS_NOCACHE | cmsFLAGS_NOOPTIMIZE;

// Errors are reported through return values; the default handler is silent.
void IgnoreError(cmsContext /*context*/, cmsUInt32Number /*code*/,
                 const char* /*text*/) {}

[[noreturn]] void Reject(const std::string& reason) {
  throw std::runtime_error("UNSUPPORTED_COLOR_SPACE: " + reason);
}

cmsColorSpaceSignature ProfileSpace(std::size_t channels) {
  switch (channels) {
    case 1:
      return cmsSigGrayData;
    case 3:
      return cmsSigRgbData;
    default:
      return cmsSigCmykData;
  }
}

Profile OpenEmbedded(cmsContext context, const std::string& data,
                     std::size_t channels) {
  if (data.size() > kMaxProfileBytes) {
    throw std::runtime_error("RESOURCE_LIMIT: ICC profile exceeds byte limit");
  }
  Profile profile(cmsOpenProfileFromMemTHR(
      context, data.data(), static_cast<cmsUInt32Number>(data.size())));
  if (!profile) Reject("invalid ICC profile");
  const cmsColorSpaceSignature expected = ProfileSpace(channels);
  if (cmsGetColorSpace(profile.get()) != expected) {
    Reject("ICC profile color space differs from /N");
  }
  const cmsProfileClassSignature profile_class =
      cmsGetDeviceClass(profile.get());
  if (profile_class != cmsSigInputClass &&
      profile_class != cmsSigDisplayClass &&
      profile_class != cmsSigOutputClass &&
      profile_class != cmsSigColorSpaceClass) {
    Reject("unsupported ICC profile class");
  }
  // CMYK profiles are LUT-based; the services layer allows only the relative
  // colorimetric intent for their colors.
  if (channels == 4) return profile;
  // LUT-based tags take precedence over matrix/TRC tags and make the result
  // depend on the rendering intent, so gray and RGB profiles with them are
  // rejected.
  static constexpr std::array<cmsTagSignature, 12> kLutTags = {
      cmsSigAToB0Tag, cmsSigAToB1Tag, cmsSigAToB2Tag, cmsSigBToA0Tag,
      cmsSigBToA1Tag, cmsSigBToA2Tag, cmsSigDToB0Tag, cmsSigDToB1Tag,
      cmsSigDToB2Tag, cmsSigBToD0Tag, cmsSigBToD1Tag, cmsSigBToD2Tag};
  if (std::ranges::any_of(kLutTags, [&profile](cmsTagSignature tag) {
        return cmsIsTag(profile.get(), tag) != 0;
      })) {
    Reject("ICC profile has LUT-based transforms");
  }
  if (cmsIsMatrixShaper(profile.get()) == 0) {
    Reject("ICC profile is not matrix/TRC");
  }
  return profile;
}

Profile ScreenProfile(cmsContext context, std::size_t channels) {
  if (channels == 3) return Profile(cmsCreate_sRGBProfileTHR(context));
  // The sRGB tone curve as an ICC type 4 parametric curve.
  static constexpr std::array<cmsFloat64Number, 5> kSrgbCurve = {
      2.4, 1.0 / 1.055, 0.055 / 1.055, 1.0 / 12.92, 0.04045};
  const Curve curve(cmsBuildParametricToneCurve(context, 4, kSrgbCurve.data()));
  return Profile(cmsCreateGrayProfileTHR(context, cmsD50_xyY(), curve.get()));
}

bool Finite(const auto& values) {
  return std::ranges::all_of(values,
                             [](double item) { return std::isfinite(item); });
}

cmsCIEXYZ WhitePoint(const SpaceSpec& spec) {
  const auto [x, y, z] = spec.white;
  if (!Finite(spec.white) || x <= 0 || z <= 0 || std::abs(y - 1.0) > 1e-9) {
    Reject("invalid white point");
  }
  return {.X = x, .Y = y, .Z = z};
}

Curve Gamma(cmsContext context, double gamma) {
  if (!std::isfinite(gamma) || gamma <= 0) Reject("invalid gamma");
  return Curve(cmsBuildGamma(context, gamma));
}

Profile CalGrayProfile(cmsContext context, const SpaceSpec& spec) {
  const cmsCIEXYZ white = WhitePoint(spec);
  cmsCIExyY white_xyy;
  cmsXYZ2xyY(&white_xyy, &white);
  const Curve curve = Gamma(context, spec.gamma[0]);
  return Profile(cmsCreateGrayProfileTHR(context, &white_xyy, curve.get()));
}

// A version 4 display profile whose colorants are the CalRGB matrix columns
// adapted from the white point to D50.
Profile CalRgbProfile(cmsContext context, const SpaceSpec& spec) {
  const cmsCIEXYZ white = WhitePoint(spec);
  if (!Finite(spec.matrix)) Reject("invalid CalRGB matrix");
  Profile profile(cmsCreateProfilePlaceholder(context));
  cmsSetProfileVersion(profile.get(), 4.3);
  cmsSetDeviceClass(profile.get(), cmsSigDisplayClass);
  cmsSetColorSpace(profile.get(), cmsSigRgbData);
  cmsSetPCS(profile.get(), cmsSigXYZData);
  cmsWriteTag(profile.get(), cmsSigMediaWhitePointTag, cmsD50_XYZ());
  static constexpr std::array<cmsTagSignature, 3> kColorants = {
      cmsSigRedColorantTag, cmsSigGreenColorantTag, cmsSigBlueColorantTag};
  static constexpr std::array<cmsTagSignature, 3> kCurves = {
      cmsSigRedTRCTag, cmsSigGreenTRCTag, cmsSigBlueTRCTag};
  for (std::size_t index = 0; index < 3; ++index) {
    const cmsCIEXYZ column = {.X = spec.matrix.at(3 * index),
                              .Y = spec.matrix.at((3 * index) + 1),
                              .Z = spec.matrix.at((3 * index) + 2)};
    cmsCIEXYZ adapted;
    cmsAdaptToIlluminant(&adapted, &white, cmsD50_XYZ(), &column);
    cmsWriteTag(profile.get(), kColorants.at(index), &adapted);
    const Curve curve = Gamma(context, spec.gamma.at(index));
    cmsWriteTag(profile.get(), kCurves.at(index), curve.get());
  }
  return profile;
}

// Lab colors convert through D50 XYZ after an explicit white point adaptation.
Profile SourceProfile(cmsContext context, const SpaceSpec& spec) {
  switch (spec.kind) {
    case SpaceKind::kIcc:
      return OpenEmbedded(context, spec.profile, spec.channels);
    case SpaceKind::kCalGray:
      return CalGrayProfile(context, spec);
    case SpaceKind::kCalRgb:
      return CalRgbProfile(context, spec);
    case SpaceKind::kLab:
      break;
  }
  WhitePoint(spec);
  const auto [amin, amax, bmin, bmax] = spec.range;
  if (!Finite(spec.range) || amin > amax || bmin > bmax) {
    Reject("invalid Lab range");
  }
  return Profile(cmsCreateXYZProfileTHR(context));
}

// Little CMS reads and writes floating-point CMYK in percent.
constexpr double kCmykScale = 100.0;

cmsUInt32Number SourceFormat(const SpaceSpec& spec) {
  if (spec.kind == SpaceKind::kLab) return TYPE_XYZ_DBL;
  switch (SourceChannels(spec)) {
    case 1:
      return TYPE_GRAY_DBL;
    case 4:
      return TYPE_CMYK_DBL;
    default:
      return TYPE_RGB_DBL;
  }
}

// Clamps a source color to its range and, for Lab, maps it to D50 XYZ.
std::vector<double> SourceInput(const SpaceSpec& spec,
                                const std::vector<double>& color) {
  if (spec.kind != SpaceKind::kLab) {
    const double scale = SourceChannels(spec) == 4 ? kCmykScale : 1.0;
    std::vector<double> input = color;
    for (double& item : input) item = std::clamp(item, 0.0, 1.0) * scale;
    return input;
  }
  const cmsCIEXYZ white = WhitePoint(spec);
  const cmsCIELab lab = {
      .L = std::clamp(color[0], 0.0, 100.0),
      .a = std::clamp(color[1], spec.range[0], spec.range[1]),
      .b = std::clamp(color[2], spec.range[2], spec.range[3])};
  cmsCIEXYZ xyz;
  cmsLab2XYZ(&white, &xyz, &lab);
  cmsCIEXYZ adapted;
  cmsAdaptToIlluminant(&adapted, &white, cmsD50_XYZ(), &xyz);
  return {adapted.X, adapted.Y, adapted.Z};
}

// Maps a transform output in D50 XYZ back to Lab under the space's white.
std::vector<double> SourceOutput(const SpaceSpec& spec,
                                 std::vector<double> output) {
  if (spec.kind != SpaceKind::kLab) {
    if (SourceChannels(spec) == 4) {
      for (double& item : output) item /= kCmykScale;
    }
    return output;
  }
  const cmsCIEXYZ white = WhitePoint(spec);
  const cmsCIEXYZ xyz = {.X = output[0], .Y = output[1], .Z = output[2]};
  cmsCIEXYZ adapted;
  cmsAdaptToIlluminant(&adapted, cmsD50_XYZ(), &white, &xyz);
  cmsCIELab lab;
  cmsXYZ2Lab(&white, &lab, &adapted);
  return {lab.L, lab.a, lab.b};
}

void CheckValues(const std::vector<std::vector<double>>& values,
                 std::size_t channels, ColorDirection direction) {
  for (const std::vector<double>& color : values) {
    if (color.size() != channels || !Finite(color)) {
      throw std::invalid_argument("color values must be finite components");
    }
    if (direction == ColorDirection::kFromScreen &&
        !std::ranges::all_of(
            color, [](double item) { return item >= 0.0 && item <= 1.0; })) {
      throw std::invalid_argument("screen colors must be in [0, 1]");
    }
  }
}

}  // namespace

std::size_t SourceChannels(const SpaceSpec& spec) {
  switch (spec.kind) {
    case SpaceKind::kIcc:
      return spec.channels;
    case SpaceKind::kCalGray:
      return 1;
    case SpaceKind::kCalRgb:
    case SpaceKind::kLab:
      break;
  }
  return 3;
}

std::size_t ScreenChannels(const SpaceSpec& spec) {
  return SourceChannels(spec) == 1 ? 1 : 3;
}

std::vector<std::vector<double>> ConvertSpaceColors(
    const SpaceSpec& spec, ColorDirection direction,
    const std::vector<std::vector<double>>& values) {
  if (spec.kind == SpaceKind::kIcc && spec.channels != 1 &&
      spec.channels != 3 && spec.channels != 4) {
    throw std::invalid_argument("ICC profiles must have 1, 3, or 4 channels");
  }
  const bool to_screen = direction == ColorDirection::kToScreen;
  CheckValues(values, to_screen ? SourceChannels(spec) : ScreenChannels(spec),
              direction);
  const Context context(cmsCreateContext(nullptr, nullptr));
  if (!context) throw std::runtime_error("cannot create color context");
  cmsSetLogErrorHandlerTHR(context.get(), IgnoreError);
  const Profile source = SourceProfile(context.get(), spec);
  const Profile screen = ScreenProfile(context.get(), ScreenChannels(spec));
  const cmsUInt32Number source_format = SourceFormat(spec);
  const cmsUInt32Number screen_format =
      ScreenChannels(spec) == 1 ? TYPE_GRAY_DBL : TYPE_RGB_DBL;
  const Transform transform(cmsCreateTransformTHR(
      context.get(), to_screen ? source.get() : screen.get(),
      to_screen ? source_format : screen_format,
      to_screen ? screen.get() : source.get(),
      to_screen ? screen_format : source_format, INTENT_RELATIVE_COLORIMETRIC,
      kFlags));
  if (!transform) Reject("cannot build a color transform");
  std::vector<std::vector<double>> result;
  result.reserve(values.size());
  for (const std::vector<double>& color : values) {
    const std::vector<double> input =
        to_screen ? SourceInput(spec, color) : color;
    std::vector<double> output(to_screen ? ScreenChannels(spec)
                                         : SourceChannels(spec));
    cmsDoTransform(transform.get(), input.data(), output.data(), 1);
    result.push_back(to_screen ? std::move(output)
                               : SourceOutput(spec, std::move(output)));
  }
  return result;
}

std::vector<std::vector<double>> ConvertProfileColors(
    const std::string& profile, std::size_t channels, ColorDirection direction,
    const std::vector<std::vector<double>>& values) {
  return ConvertSpaceColors(
      {.kind = SpaceKind::kIcc, .profile = profile, .channels = channels},
      direction, values);
}

}  // namespace nvert_native
