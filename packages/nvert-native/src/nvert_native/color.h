// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_COLOR_H_
#define NVERT_NATIVE_COLOR_H_

#include <array>
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

namespace nvert_native {

// The largest embedded ICC profile that ConvertSpaceColors accepts.
inline constexpr std::size_t kMaxProfileBytes = std::size_t{4} * 1024 * 1024;

// kToScreen maps source colors to screen colors; kFromScreen maps back.
enum class ColorDirection : std::uint8_t { kToScreen, kFromScreen };

// The CIE-based source spaces that convert to screen colors.
enum class SpaceKind : std::uint8_t { kIcc, kCalGray, kCalRgb, kLab };

// One CIE-based color space. Unused fields keep their defaults.
struct SpaceSpec {
  SpaceKind kind = SpaceKind::kIcc;
  // kIcc: the embedded profile and its component count: 1, 3, or 4.
  std::string profile;
  std::size_t channels = 3;
  // kCalGray, kCalRgb, kLab: the diffuse white point in XYZ, with Y = 1.
  std::array<double, 3> white{};
  // kCalGray uses gamma[0]; kCalRgb uses all three.
  std::array<double, 3> gamma{1, 1, 1};
  // kCalRgb: [XA YA ZA XB YB ZB XC YC ZC], in PDF order.
  std::array<double, 9> matrix{1, 0, 0, 0, 1, 0, 0, 0, 1};
  // kLab: [amin amax bmin bmax].
  std::array<double, 4> range{-100, 100, -100, 100};
};

// Returns the number of source components of a space: one for gray spaces,
// four for CMYK profiles, and three otherwise.
std::size_t SourceChannels(const SpaceSpec& spec);

// Returns the number of screen components of a space: one for gray spaces,
// three otherwise, including CMYK.
std::size_t ScreenChannels(const SpaceSpec& spec);

// Converts colors between a CIE-based space and the screen space: encoded
// sRGB, or a D50 gray with the sRGB tone curve for gray spaces. Gray and RGB
// ICC profiles must be matrix/TRC; CMYK profiles may use LUTs. CalRGB
// colorants and Lab colors are adapted from their white point to D50 with
// the Bradford transform. Transforms use the relative
// colorimetric intent without black-point compensation, caching, or
// optimization. Source colors are clamped to the space's range: [0, 1], or L*
// in [0, 100] and a* and b* in the Lab range; screen colors must be in
// [0, 1]. Results are not clamped.
//
// Throws std::runtime_error whose message starts with UNSUPPORTED_COLOR_SPACE
// for an invalid or unqualified space, RESOURCE_LIMIT for an oversized
// profile, and std::invalid_argument for malformed values.
std::vector<std::vector<double>> ConvertSpaceColors(
    const SpaceSpec& spec, ColorDirection direction,
    const std::vector<std::vector<double>>& values);

// Converts colors through an embedded ICC profile; see ConvertSpaceColors.
std::vector<std::vector<double>> ConvertProfileColors(
    const std::string& profile, std::size_t channels, ColorDirection direction,
    const std::vector<std::vector<double>>& values);

}  // namespace nvert_native

#endif  // NVERT_NATIVE_COLOR_H_
