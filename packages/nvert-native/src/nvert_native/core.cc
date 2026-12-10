// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include <algorithm>
#include <cstddef>
#include <map>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <lcms2.h>
#include <nanobind/nanobind.h>
#include <nanobind/stl/array.h>   // IWYU pragma: keep (std::array casters)
#include <nanobind/stl/string.h>  // IWYU pragma: keep (std::string casters)
#include <nanobind/stl/vector.h>  // IWYU pragma: keep (std::vector casters)
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFObjectHandle.hh>

#include "nvert_native/color.h"
#include "nvert_native/interpret.h"
#include "nvert_native/memory.h"
#include "nvert_native/scan.h"

namespace nb = nanobind;

namespace nvert_native {
namespace {

// Structural counts and native library versions of one PDF.
struct ReaderSummary {
  std::string pdf_version;
  std::size_t page_count;
  std::size_t approximate_object_count;
  bool encrypted;
  std::string qpdf_version;
  int lcms_version;
};

ReaderSummary InspectFile(const std::string& path) {
  QPDF pdf;
  pdf.setAttemptRecovery(false);
  pdf.processFile(path.c_str());
  return {.pdf_version = pdf.getPDFVersion(),
          .page_count = pdf.getAllPages().size(),
          .approximate_object_count = pdf.getObjectCount(),
          .encrypted = pdf.isEncrypted(),
          .qpdf_version = QPDF::QPDFVersion(),
          .lcms_version = cmsGetEncodedCMMversion()};
}

std::vector<LexicalSpan> ScanStream(const std::string& path, int object_number,
                                    int generation,
                                    std::size_t max_decoded_bytes,
                                    std::size_t max_tokens) {
  if (object_number <= 0 || generation < 0 || max_decoded_bytes == 0 ||
      max_tokens == 0) {
    throw std::invalid_argument("invalid stream reference or scan limit");
  }
  QPDF pdf;
  pdf.setAttemptRecovery(false);
  pdf.processFile(path.c_str());
  const std::string decoded =
      DecodeStream(pdf.getObject(object_number, generation), max_decoded_bytes);
  return ScanDecoded(decoded,
                     {{.object_number = object_number,
                       .generation = generation,
                       .start = 0,
                       .end = decoded.size()}},
                     max_tokens);
}

std::vector<LexicalSpan> ScanPageContents(const std::string& path,
                                          std::size_t page_index,
                                          std::size_t max_decoded_bytes,
                                          std::size_t max_tokens,
                                          std::size_t max_streams) {
  if (max_decoded_bytes == 0 || max_tokens == 0 || max_streams == 0) {
    throw std::invalid_argument("scan limits must be positive");
  }
  QPDF pdf;
  pdf.setAttemptRecovery(false);
  pdf.processFile(path.c_str());
  const std::vector<QPDFObjectHandle>& pages = pdf.getAllPages();
  if (page_index >= pages.size()) {
    throw std::invalid_argument("page index is outside the document");
  }
  const DecodedPage page =
      DecodePageContents(pages[page_index], max_decoded_bytes, max_streams);
  return ScanDecoded(page.decoded, page.segments, max_tokens);
}

std::vector<PageInterpretation> InterpretPagesBinding(
    const std::string& path, const std::vector<std::size_t>& page_indexes,
    std::size_t max_decoded_bytes, std::size_t max_tokens,
    std::size_t max_streams, std::size_t max_stack_depth,
    std::size_t max_operands, std::size_t max_form_depth,
    std::size_t max_invocations) {
  return InterpretPages(path, page_indexes,
                        {.max_decoded_bytes = max_decoded_bytes,
                         .max_tokens = max_tokens,
                         .max_streams = max_streams,
                         .max_stack_depth = max_stack_depth,
                         .max_operands = max_operands,
                         .max_form_depth = max_form_depth,
                         .max_invocations = max_invocations});
}

// Builds a space from a kind name and its flat parameters: CalGray takes the
// white point and gamma, CalRGB the white point, three gammas, and the
// matrix, and Lab the white point and range.
SpaceSpec SpaceFromParameters(const std::string& kind, const nb::bytes& profile,
                              std::size_t channels,
                              const std::vector<double>& parameters) {
  static const std::map<std::string, std::pair<SpaceKind, std::size_t>> kKinds =
      {{"icc", {SpaceKind::kIcc, 0}},
       {"calgray", {SpaceKind::kCalGray, 4}},
       {"calrgb", {SpaceKind::kCalRgb, 15}},
       {"lab", {SpaceKind::kLab, 7}}};
  const auto found = kKinds.find(kind);
  if (found == kKinds.end() || parameters.size() != found->second.second) {
    throw std::invalid_argument("unknown color space kind or parameters");
  }
  SpaceSpec spec{.kind = found->second.first,
                 .profile = std::string(profile.c_str(), profile.size()),
                 .channels = channels};
  if (spec.kind == SpaceKind::kIcc) return spec;
  std::copy_n(parameters.begin(), 3, spec.white.begin());
  if (spec.kind == SpaceKind::kCalGray) {
    spec.gamma[0] = parameters[3];
  } else if (spec.kind == SpaceKind::kCalRgb) {
    std::copy_n(parameters.begin() + 3, 3, spec.gamma.begin());
    std::copy_n(parameters.begin() + 6, 9, spec.matrix.begin());
  } else {
    std::copy_n(parameters.begin() + 3, 4, spec.range.begin());
  }
  if (SourceChannels(spec) != channels) {
    throw std::invalid_argument("channel count differs from the space");
  }
  return spec;
}

std::vector<std::vector<double>> ConvertSpaceColorsBinding(
    const std::string& kind, const nb::bytes& profile, std::size_t channels,
    const std::vector<double>& parameters, bool to_screen,
    const std::vector<std::vector<double>>& values) {
  return ConvertSpaceColors(
      SpaceFromParameters(kind, profile, channels, parameters),
      to_screen ? ColorDirection::kToScreen : ColorDirection::kFromScreen,
      values);
}

std::vector<std::vector<double>> ConvertProfileColorsBinding(
    const nb::bytes& profile, std::size_t channels, bool to_screen,
    const std::vector<std::vector<double>>& values) {
  return ConvertProfileColors(
      std::string(profile.c_str(), profile.size()), channels,
      to_screen ? ColorDirection::kToScreen : ColorDirection::kFromScreen,
      values);
}

}  // namespace
}  // namespace nvert_native

// The nanobind module macro defines static C entry points that it requires.
// NOLINTNEXTLINE(misc-use-anonymous-namespace,modernize-avoid-c-arrays)
NB_MODULE(_core, module) {
  using nvert_native::BackgroundCandidate;
  using nvert_native::BlendUse;
  using nvert_native::Blocker;
  using nvert_native::ClipBox;
  using nvert_native::ColorOp;
  using nvert_native::ImagePlacement;
  using nvert_native::Invocation;
  using nvert_native::LexicalSpan;
  using nvert_native::PageInterpretation;
  using nvert_native::PaintUse;
  using nvert_native::ReaderSummary;
  using nvert_native::ShadingUse;
  using nvert_native::TextCoverage;

  nb::class_<ReaderSummary>(module, "ReaderSummary")
      .def_ro("pdf_version", &ReaderSummary::pdf_version)
      .def_ro("page_count", &ReaderSummary::page_count)
      .def_ro("approximate_object_count",
              &ReaderSummary::approximate_object_count)
      .def_ro("encrypted", &ReaderSummary::encrypted)
      .def_ro("qpdf_version", &ReaderSummary::qpdf_version)
      .def_ro("lcms_version", &ReaderSummary::lcms_version);
  nb::class_<LexicalSpan>(module, "LexicalSpan")
      .def_ro("object_number", &LexicalSpan::object_number)
      .def_ro("generation", &LexicalSpan::generation)
      .def_ro("offset", &LexicalSpan::offset)
      .def_ro("length", &LexicalSpan::length)
      .def_ro("kind", &LexicalSpan::kind)
      .def_prop_ro("raw", [](const LexicalSpan& span) {
        return nb::bytes(span.raw.data(), span.raw.size());
      });
  nb::class_<ColorOp>(module, "ColorOp")
      .def_ro("instruction", &ColorOp::instruction)
      .def_ro("target", &ColorOp::target)
      .def_ro("op", &ColorOp::op)
      .def_ro("family", &ColorOp::family)
      .def_prop_ro("resource",
                   [](const ColorOp& op) {
                     return nb::bytes(op.resource.data(), op.resource.size());
                   })
      .def_ro("operand_spans", &ColorOp::operand_spans)
      .def_ro("first_span", &ColorOp::first_span)
      .def_ro("operator_span", &ColorOp::operator_span)
      .def_ro("space_source", &ColorOp::space_source)
      .def_ro("invocation", &ColorOp::invocation)
      .def_ro("profile_object", &ColorOp::profile_object)
      .def_ro("profile_generation", &ColorOp::profile_generation);
  nb::class_<PaintUse>(module, "PaintUse")
      .def_ro("instruction", &PaintUse::instruction)
      .def_ro("kind", &PaintUse::kind)
      .def_ro("render_mode", &PaintUse::render_mode)
      .def_ro("intent", &PaintUse::intent)
      .def_ro("fill_overprint", &PaintUse::fill_overprint)
      .def_ro("stroke_overprint", &PaintUse::stroke_overprint)
      .def_ro("transfer_function", &PaintUse::transfer_function)
      .def_ro("uses_fill", &PaintUse::uses_fill)
      .def_ro("uses_stroke", &PaintUse::uses_stroke)
      .def_ro("fill_source", &PaintUse::fill_source)
      .def_ro("stroke_source", &PaintUse::stroke_source)
      .def_ro("start_span", &PaintUse::start_span)
      .def_ro("operator_span", &PaintUse::operator_span)
      .def_ro("invocation", &PaintUse::invocation)
      .def_ro("has_bbox", &PaintUse::has_bbox)
      .def_ro("bbox", &PaintUse::bbox);
  nb::class_<TextCoverage>(module, "TextCoverage")
      .def_ro("operator_span", &TextCoverage::operator_span)
      .def_ro("invocation", &TextCoverage::invocation)
      .def_ro("axis", &TextCoverage::axis)
      .def_ro("extent", &TextCoverage::extent);
  nb::class_<ShadingUse>(module, "ShadingUse")
      .def_ro("instruction", &ShadingUse::instruction)
      .def_ro("kind", &ShadingUse::kind)
      .def_prop_ro("resource",
                   [](const ShadingUse& use) {
                     return nb::bytes(use.resource.data(), use.resource.size());
                   })
      .def_ro("shading_object", &ShadingUse::shading_object)
      .def_ro("shading_generation", &ShadingUse::shading_generation)
      .def_ro("pattern_object", &ShadingUse::pattern_object)
      .def_ro("pattern_generation", &ShadingUse::pattern_generation)
      .def_ro("operator_span", &ShadingUse::operator_span)
      .def_ro("invocation", &ShadingUse::invocation)
      .def_ro("intent", &ShadingUse::intent)
      .def_ro("overprint", &ShadingUse::overprint)
      .def_ro("transparent", &ShadingUse::transparent)
      .def_ro("transfer_function", &ShadingUse::transfer_function)
      .def_ro("protected_role", &ShadingUse::protected_role)
      .def_ro("has_bbox", &ShadingUse::has_bbox)
      .def_ro("bbox", &ShadingUse::bbox);
  nb::class_<BlendUse>(module, "BlendUse")
      .def_ro("instruction", &BlendUse::instruction)
      .def_prop_ro("resource",
                   [](const BlendUse& use) {
                     return nb::bytes(use.resource.data(), use.resource.size());
                   })
      .def_ro("state_object", &BlendUse::state_object)
      .def_ro("state_generation", &BlendUse::state_generation)
      .def_ro("modes", &BlendUse::modes)
      .def_ro("operator_span", &BlendUse::operator_span)
      .def_ro("invocation", &BlendUse::invocation)
      .def_ro("protected_role", &BlendUse::protected_role);
  nb::class_<ClipBox>(module, "ClipBox")
      .def_ro("matrix", &ClipBox::matrix)
      .def_ro("box", &ClipBox::box);
  nb::class_<BackgroundCandidate>(module, "BackgroundCandidate")
      .def_ro("kind", &BackgroundCandidate::kind)
      .def_ro("paint", &BackgroundCandidate::paint)
      .def_ro("geometry_known", &BackgroundCandidate::geometry_known)
      .def_ro("ctm", &BackgroundCandidate::ctm)
      .def_ro("single_rect", &BackgroundCandidate::single_rect)
      .def_ro("rect", &BackgroundCandidate::rect)
      .def_ro("clips", &BackgroundCandidate::clips)
      .def_ro("clipped", &BackgroundCandidate::clipped)
      .def_ro("transparent", &BackgroundCandidate::transparent)
      .def_ro("optional", &BackgroundCandidate::optional)
      .def_ro("grouped", &BackgroundCandidate::grouped);
  nb::class_<ImagePlacement>(module, "ImagePlacement")
      .def_ro("instruction", &ImagePlacement::instruction)
      .def_ro("operator_span", &ImagePlacement::operator_span)
      .def_ro("invocation", &ImagePlacement::invocation)
      .def_ro("object_number", &ImagePlacement::object_number)
      .def_ro("generation", &ImagePlacement::generation)
      .def_prop_ro("resource",
                   [](const ImagePlacement& image) {
                     return nb::bytes(image.resource.data(),
                                      image.resource.size());
                   })
      .def_ro("has_bbox", &ImagePlacement::has_bbox)
      .def_ro("bbox", &ImagePlacement::bbox)
      .def_ro("ctm", &ImagePlacement::ctm)
      .def_ro("opaque", &ImagePlacement::opaque)
      .def_ro("canvas_cover_eligible", &ImagePlacement::canvas_cover_eligible)
      .def_ro("transfer_function", &ImagePlacement::transfer_function);
  nb::class_<Invocation>(module, "Invocation")
      .def_ro("kind", &Invocation::kind)
      .def_ro("parent", &Invocation::parent)
      .def_ro("object_number", &Invocation::object_number)
      .def_ro("generation", &Invocation::generation)
      .def_prop_ro("resource",
                   [](const Invocation& invocation) {
                     return nb::bytes(invocation.resource.data(),
                                      invocation.resource.size());
                   })
      .def_ro("caller_span", &Invocation::caller_span)
      .def_ro("first_span", &Invocation::first_span)
      .def_ro("span_count", &Invocation::span_count)
      .def_ro("depth", &Invocation::depth);
  nb::class_<Blocker>(module, "Blocker")
      .def_ro("code", &Blocker::code)
      .def_ro("span", &Blocker::span)
      .def_ro("message", &Blocker::message);
  nb::class_<PageInterpretation>(module, "PageInterpretation")
      .def_ro("page_index", &PageInterpretation::page_index)
      .def_ro("spans", &PageInterpretation::spans)
      .def_ro("invocations", &PageInterpretation::invocations)
      .def_ro("color_ops", &PageInterpretation::color_ops)
      .def_ro("paints", &PageInterpretation::paints)
      .def_ro("text_coverage", &PageInterpretation::text_coverage)
      .def_ro("shadings", &PageInterpretation::shadings)
      .def_ro("blends", &PageInterpretation::blends)
      .def_ro("blockers", &PageInterpretation::blockers)
      .def_ro("blocker_count", &PageInterpretation::blocker_count)
      .def_ro("images_skipped", &PageInterpretation::images_skipped)
      .def_ro("graphics_state_uses", &PageInterpretation::graphics_state_uses)
      .def_ro("background", &PageInterpretation::background)
      .def_ro("images", &PageInterpretation::images);
  module.def("inspect_file", &nvert_native::InspectFile, nb::arg("path"));
  module.def("set_allocation_budget", &nvert_native::SetAllocationBudget,
             nb::arg("budget"));
  module.def("inline_header_names", [] {
    const auto names = [](const auto& table) {
      nb::list items;
      for (const nvert_native::InlineName& entry : table) {
        items.append(nb::make_tuple(std::string(entry.abbreviation),
                                    std::string(entry.name), entry.channels));
      }
      return items;
    };
    nb::list depths;
    for (const int depth : nvert_native::kInlineBitDepths) depths.append(depth);
    nb::dict table;
    table["keys"] = names(nvert_native::kInlineKeys);
    table["color_spaces"] = names(nvert_native::kInlineColorSpaces);
    table["filters"] = names(nvert_native::kInlineFilters);
    table["bit_depths"] = depths;
    return table;
  });
  module.def("scan_stream", &nvert_native::ScanStream, nb::arg("path"),
             nb::arg("object_number"), nb::arg("generation"),
             nb::arg("max_decoded_bytes"), nb::arg("max_tokens"));
  module.def("scan_page_contents", &nvert_native::ScanPageContents,
             nb::arg("path"), nb::arg("page_index"),
             nb::arg("max_decoded_bytes"), nb::arg("max_tokens"),
             nb::arg("max_streams"));
  module.def("convert_profile_colors",
             &nvert_native::ConvertProfileColorsBinding, nb::arg("profile"),
             nb::arg("channels"), nb::arg("to_screen"), nb::arg("values"));
  module.def("convert_space_colors", &nvert_native::ConvertSpaceColorsBinding,
             nb::arg("kind"), nb::arg("profile"), nb::arg("channels"),
             nb::arg("parameters"), nb::arg("to_screen"), nb::arg("values"));
  module.def("interpret_pages", &nvert_native::InterpretPagesBinding,
             nb::arg("path"), nb::arg("page_indexes"),
             nb::arg("max_decoded_bytes"), nb::arg("max_tokens"),
             nb::arg("max_streams"), nb::arg("max_stack_depth"),
             nb::arg("max_operands"), nb::arg("max_form_depth"),
             nb::arg("max_invocations"));
}
