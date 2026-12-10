// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/interpret.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <map>
#include <numbers>
#include <set>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <unordered_map>
#include <utility>
#include <vector>

#include <qpdf/QPDF.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFPageObjectHelper.hh>

#include "nvert_native/scan.h"

namespace nvert_native {
namespace {

constexpr std::int64_t kInitial = -1;

// One operand: a single token or a complete array or dictionary.
struct Operand {
  std::string kind;
  std::size_t first_span;
  // The normalized name for names, the raw token bytes otherwise.
  std::string value;
};

struct ColorState {
  std::string family = "DeviceGray";
  std::size_t components = 1;
  bool supported = true;
  std::int64_t space_source = kInitial;
  std::int64_t color_source = kInitial;
  // The ICC profile stream of an ICCBased space.
  QPDFObjGen profile;
  // The tiling pattern and its name that scn or SCN selected in a Pattern
  // space; uninitialized for the initial "no pattern" color.
  QPDFObjectHandle pattern;
  std::string pattern_name;
  bool pattern_colored = false;
};

struct GraphicsState {
  ColorState fill;
  ColorState stroke;
  int render_mode = 0;
  bool type3_font = false;
  // The selected Type 3 font dictionary when type3_font is set.
  QPDFObjectHandle font;
  double font_size = 0.0;
  double horizontal_scale = 1.0;
  // Geometry facts reported for background classification.
  Matrix ctm = kIdentity;
  double line_width = 1.0;
  double miter_limit = 10.0;
  bool stroke_geometry_known = true;
  bool geometry_known = true;
  std::vector<ClipBox> clips;
  bool clipped = false;
  // Default user space bounds of the clip, when one is known. A clip only
  // shrinks, so an unbounded clipping path keeps the previous bounds.
  bool clip_known = false;
  Box clip_box{};
  double fill_alpha = 1.0;
  bool soft_mask = false;
  // A non-normal blend mode is selected.
  bool blended = false;
  std::string intent = "RelativeColorimetric";
  bool fill_overprint = false;
  bool stroke_overprint = false;
  bool transfer_function = false;
  // Inherited from the invoking content: optional content or a /OC Form.
  bool optional = false;
  bool grouped = false;
  // The nearest transparency group composites in a subtractive space.
  bool subtractive_group = false;
};

// The colors of the showing text that one Type 3 glyph description paints.
struct GlyphUse {
  bool inherits_fill = false;
  bool inherits_stroke = false;
  bool inherited_transfer_function = false;
  bool bounds_known = true;
  bool has_bounds = false;
  Box bounds{};
};

enum class ContentKind : std::uint8_t { kPage, kForm, kGlyph };

// A glyph description declares its color behavior with its first operator.
enum class GlyphMode : std::uint8_t { kUnknown, kColored, kUncolored };

// State shared by every invocation that one page executes.
struct PageContext {
  const InterpretLimits* limits;
  PageInterpretation* result;
  std::size_t instruction = 0;
  std::size_t decoded_bytes = 0;
  // The page group composites in a subtractive space.
  bool page_subtractive = false;
  // Forms being executed, outermost first, to detect recursion.
  std::vector<QPDFObjGen> active_forms;
  // Invocations with different callers or fonts can resolve the same name to
  // different resources.
  std::map<std::tuple<QPDFObjGen, std::size_t, std::size_t, bool, bool>,
           GlyphUse>
      glyphs;
  std::set<std::pair<QPDFObjGen, std::size_t>> soft_masks;
  std::set<std::tuple<QPDFObjGen, std::size_t, bool>> patterns;
  std::vector<QPDFObjectHandle> fonts;
  // Set once the page content has run and annotation appearances run.
  bool annotations = false;

  std::size_t FontIdentity(const QPDFObjectHandle& font) {
    for (std::size_t index = 0; index < fonts.size(); ++index) {
      if (fonts[index].isSameObjectAs(font)) return index;
    }
    fonts.push_back(font);
    return fonts.size() - 1;
  }
};

// The family of a color space and the blocker it raises, if any.
struct SpaceInfo {
  std::string family;
  std::size_t components;
  std::string code;
  QPDFObjGen profile;
};

int HexValue(char digit) {
  if (digit >= '0' && digit <= '9') return digit - '0';
  if (digit >= 'a' && digit <= 'f') return digit - 'a' + 10;
  if (digit >= 'A' && digit <= 'F') return digit - 'A' + 10;
  return -1;
}

// Decodes #xx escapes so names compare equal to qpdf dictionary keys.
std::string NormalizeName(const std::string& raw) {
  std::string name;
  name.reserve(raw.size());
  for (std::size_t i = 0; i < raw.size(); ++i) {
    if (raw[i] == '#' && i + 2 < raw.size()) {
      const int high = HexValue(raw[i + 1]);
      const int low = HexValue(raw[i + 2]);
      if (high >= 0 && low >= 0) {
        name.push_back(static_cast<char>((high * 16) + low));
        i += 2;
        continue;
      }
    }
    name.push_back(raw[i]);
  }
  return name;
}

SpaceInfo DeviceSpace(const std::string& name) {
  if (name == "/DeviceGray") {
    return {.family = "DeviceGray", .components = 1, .code = ""};
  }
  if (name == "/DeviceRGB") {
    return {.family = "DeviceRGB", .components = 3, .code = ""};
  }
  if (name == "/DeviceCMYK") {
    // The services layer finds the source profile of CMYK colors.
    return {.family = "DeviceCMYK", .components = 4, .code = ""};
  }
  // A Pattern space without a base selects colored patterns.
  if (name == "/Pattern") {
    return {.family = "Pattern", .components = 0, .code = ""};
  }
  return {.family = "", .components = 0, .code = ""};
}

// Returns the device space that a g, rg, or k operator selects.
SpaceInfo DeviceOperatorSpace(const std::string& lower_op) {
  if (lower_op == "g") return DeviceSpace("/DeviceGray");
  if (lower_op == "rg") return DeviceSpace("/DeviceRGB");
  return DeviceSpace("/DeviceCMYK");
}

// Viewers use RelativeColorimetric for an intent name they do not know.
std::string IntentName(const std::string& name) {
  for (const char* known :
       {"AbsoluteColorimetric", "Perceptual", "Saturation"}) {
    if (name == std::string("/") + known) return known;
  }
  return "RelativeColorimetric";
}

SpaceInfo UnsupportedSpace(const std::string& family) {
  return {.family = family, .components = 0, .code = "UNSUPPORTED_COLOR_SPACE"};
}

// Reports whether an optional ICCBased /Range is the default [0 1 ...].
bool DefaultRange(const QPDFObjectHandle& range, std::size_t components) {
  if (range.isNull()) return true;
  if (!range.isArray() ||
      static_cast<std::size_t>(range.getArrayNItems()) != 2 * components) {
    return false;
  }
  for (std::size_t index = 0; index < 2 * components; ++index) {
    const QPDFObjectHandle item = range.getArrayItem(static_cast<int>(index));
    double value = 0;
    if (!item.getValueAsNumber(value) || value != (index % 2 == 0 ? 0 : 1)) {
      return false;
    }
  }
  return true;
}

// Resolves [/ICCBased stream] with one, three, or four components and the
// default range. The services layer validates the profile itself.
SpaceInfo IccSpace(const QPDFObjectHandle& value) {
  const QPDFObjectHandle stream = value.getArrayNItems() == 2
                                      ? value.getArrayItem(1)
                                      : QPDFObjectHandle::newNull();
  if (!stream.isStream()) return UnsupportedSpace("ICCBased");
  const QPDFObjectHandle dictionary = stream.getDict();
  const QPDFObjectHandle count = dictionary.getKey("/N");
  if (!count.isInteger() ||
      (count.getIntValue() != 1 && count.getIntValue() != 3 &&
       count.getIntValue() != 4)) {
    return UnsupportedSpace("ICCBased");
  }
  const auto components = static_cast<std::size_t>(count.getIntValue());
  if (!DefaultRange(dictionary.getKey("/Range"), components)) {
    return UnsupportedSpace("ICCBased");
  }
  return {.family = "ICCBased",
          .components = components,
          .code = "",
          .profile = stream.getObjGen()};
}

// Resolves [/CalGray dict], [/CalRGB dict], or [/Lab dict]. The services
// layer validates the dictionary.
SpaceInfo CieSpace(const std::string& family, const QPDFObjectHandle& value) {
  const std::string label = family.substr(1);
  if (value.getArrayNItems() != 2 || !value.getArrayItem(1).isDictionary()) {
    return UnsupportedSpace(label);
  }
  return {.family = label,
          .components = family == "/CalGray" ? std::size_t{1} : 3,
          .code = ""};
}

// Resolves a space that can be the base of Indexed or the alternate of
// Separation and DeviceN: a device space, ICCBased, CalGray, CalRGB, or Lab.
SpaceInfo BaseSpace(const QPDFObjectHandle& value) {
  if (value.isName()) {
    const SpaceInfo device = DeviceSpace(value.getName());
    return device.family.empty() || device.family == "Pattern"
               ? UnsupportedSpace("Unknown")
               : device;
  }
  if (!value.isArray() || value.getArrayNItems() == 0 ||
      !value.getArrayItem(0).isName()) {
    return UnsupportedSpace("Unknown");
  }
  const std::string family = value.getArrayItem(0).getName();
  if (family == "/ICCBased") return IccSpace(value);
  if (family == "/CalGray" || family == "/CalRGB" || family == "/Lab") {
    return CieSpace(family, value);
  }
  SpaceInfo device = DeviceSpace(family);
  if (!device.family.empty() && device.family != "Pattern" &&
      value.getArrayNItems() == 1) {
    return device;
  }
  return UnsupportedSpace(family.substr(1));
}

// A special space takes its blocker, if any, from its base or alternate.
SpaceInfo SpecialSpace(const std::string& family, std::size_t components,
                       const SpaceInfo& base) {
  if (base.components == 0) return UnsupportedSpace(family);
  return {.family = family, .components = components, .code = base.code};
}

// Resolves [/Indexed base hival lookup] with hival in [0, 255].
SpaceInfo IndexedSpace(const QPDFObjectHandle& value) {
  if (value.getArrayNItems() != 4) return UnsupportedSpace("Indexed");
  const QPDFObjectHandle hival = value.getArrayItem(2);
  const QPDFObjectHandle lookup = value.getArrayItem(3);
  if (!hival.isInteger() || hival.getIntValue() < 0 ||
      hival.getIntValue() > 255 || (!lookup.isString() && !lookup.isStream())) {
    return UnsupportedSpace("Indexed");
  }
  return SpecialSpace("Indexed", 1, BaseSpace(value.getArrayItem(1)));
}

bool IntegerEquals(const QPDFObjectHandle& value, std::int64_t expected) {
  return value.isInteger() && value.getIntValue() == expected;
}

// Resolves [/Pattern] for colored and [/Pattern base] for uncolored patterns.
SpaceInfo PatternSpace(const QPDFObjectHandle& value) {
  if (value.getArrayNItems() == 1) return DeviceSpace("/Pattern");
  if (value.getArrayNItems() != 2) return UnsupportedSpace("Pattern");
  const SpaceInfo base = BaseSpace(value.getArrayItem(1));
  return SpecialSpace("Pattern", base.components, base);
}

bool IsFunction(const QPDFObjectHandle& value) {
  return value.isDictionary() || value.isStream();
}

// Resolves [/Separation name alternate tint] and
// [/DeviceN names alternate tint attributes?] with at most 32 colorants.
SpaceInfo ColorantSpace(const std::string& family,
                        const QPDFObjectHandle& value) {
  const std::string label = family.substr(1);
  const int items = value.getArrayNItems();
  const bool separation = family == "/Separation";
  if (items != 4 && (separation || items != 5)) return UnsupportedSpace(label);
  const QPDFObjectHandle names = value.getArrayItem(1);
  std::size_t components = 1;
  if (separation) {
    if (!names.isName()) return UnsupportedSpace(label);
  } else {
    if (!names.isArray() || names.getArrayNItems() == 0 ||
        names.getArrayNItems() > 32 ||
        !std::ranges::all_of(
            names.getArrayAsVector(),
            [](const QPDFObjectHandle& name) { return name.isName(); })) {
      return UnsupportedSpace(label);
    }
    components = static_cast<std::size_t>(names.getArrayNItems());
  }
  if (!IsFunction(value.getArrayItem(3))) return UnsupportedSpace(label);
  return SpecialSpace(label, components, BaseSpace(value.getArrayItem(2)));
}

bool IsNumber(const Operand& operand) {
  return operand.kind == "integer" || operand.kind == "real";
}

std::string Lowercase(std::string text) {
  for (char& character : text) {
    character =
        static_cast<char>(std::tolower(static_cast<unsigned char>(character)));
  }
  return text;
}

// Returns the matrix that applies first, then second.
Matrix Compose(const Matrix& first, const Matrix& second) {
  return {(first[0] * second[0]) + (first[1] * second[2]),
          (first[0] * second[1]) + (first[1] * second[3]),
          (first[2] * second[0]) + (first[3] * second[2]),
          (first[2] * second[1]) + (first[3] * second[3]),
          (first[4] * second[0]) + (first[5] * second[2]) + second[4],
          (first[4] * second[1]) + (first[5] * second[3]) + second[5]};
}

// Grows box to contain (x, y) under matrix; an empty box takes the point.
void Extend(const Matrix& matrix, double x, double y, bool* has_box, Box* box) {
  const double device_x = (matrix[0] * x) + (matrix[2] * y) + matrix[4];
  const double device_y = (matrix[1] * x) + (matrix[3] * y) + matrix[5];
  if (!*has_box) {
    *box = {device_x, device_y, device_x, device_y};
    *has_box = true;
    return;
  }
  (*box)[0] = std::min((*box)[0], device_x);
  (*box)[1] = std::min((*box)[1], device_y);
  (*box)[2] = std::max((*box)[2], device_x);
  (*box)[3] = std::max((*box)[3], device_y);
}

// Returns the bounds of the unit square under matrix.
Box UnitSquare(const Matrix& matrix) {
  bool has_box = false;
  Box box{};
  for (const auto& [x, y] : {std::pair{0.0, 0.0}, std::pair{1.0, 0.0},
                             std::pair{0.0, 1.0}, std::pair{1.0, 1.0}}) {
    Extend(matrix, x, y, &has_box, &box);
  }
  return box;
}

template <std::size_t N>
bool AllFinite(const std::array<double, N>& values) {
  return std::ranges::all_of(values, [](double v) { return std::isfinite(v); });
}

// Reads a numeric array of exactly N items; returns false otherwise.
template <std::size_t N>
bool ReadNumbers(const QPDFObjectHandle& array, std::array<double, N>* out) {
  if (!array.isArray() || array.getArrayNItems() != static_cast<int>(N)) {
    return false;
  }
  for (std::size_t i = 0; i < N; ++i) {
    const QPDFObjectHandle item = array.getArrayItem(static_cast<int>(i));
    if (!item.isNumber()) return false;
    (*out)[i] = item.getNumericValue();
  }
  return AllFinite(*out);
}

// Reads an optional Form /Matrix, which defaults to the identity.
bool ReadMatrix(const QPDFObjectHandle& value, Matrix* matrix) {
  *matrix = kIdentity;
  return value.isNull() || ReadNumbers(value, matrix);
}

// Reads a rectangle and normalizes its corners.
bool ReadBox(const QPDFObjectHandle& value, Box* box) {
  if (!ReadNumbers(value, box)) return false;
  *box = {std::min((*box)[0], (*box)[2]), std::min((*box)[1], (*box)[3]),
          std::max((*box)[0], (*box)[2]), std::max((*box)[1], (*box)[3])};
  return true;
}

// Glyph content uses local glyph coordinates; the showing text transform is
// applied only after its marks have been checked against the font box.
GraphicsState GlyphState() {
  GraphicsState state;
  for (ColorState* color : {&state.fill, &state.stroke}) {
    *color = {.family = "Inherited",
              .components = 0,
              .supported = false,
              .space_source = kInheritedColor,
              .color_source = kInheritedColor};
  }
  return state;
}

// Maps single-byte codes to glyph names through a Differences array.
std::map<int, std::string> DifferenceNames(const QPDFObjectHandle& font) {
  std::map<int, std::string> names;
  const QPDFObjectHandle differences =
      font.getKeyIfDict("/Encoding").getKeyIfDict("/Differences");
  if (!differences.isArray()) return names;
  int code = -1;
  for (const QPDFObjectHandle& item : differences.getArrayAsVector()) {
    if (item.isInteger()) {
      code = item.getIntValueAsInt();
    } else if (item.isName() && code >= 0 && code <= 255) {
      names[code] = item.getName();
      ++code;
    }
  }
  return names;
}

// Decodes a string token that the scanner already validated.
std::string StringValue(const std::string& raw) {
  return QPDFObjectHandle::parse(raw).getStringValue();
}

std::vector<LexicalSpan> ScanForInterpretation(
    const std::string& decoded, const std::vector<StreamSegment>& segments,
    std::size_t max_tokens) {
  try {
    return ScanDecoded(decoded, segments, max_tokens);
  } catch (const std::runtime_error& error) {
    if (!std::string(error.what()).starts_with("UNSUPPORTED_INLINE_IMAGE:")) {
      throw;
    }
    bool stopped = false;
    return ScanDecoded(decoded, segments, max_tokens, &stopped);
  }
}

// The component count of an ICCBased group space, or 0 when it is invalid.
std::int64_t IccComponents(const QPDFObjectHandle& space) {
  if (!space.isArray() || space.getArrayNItems() != 2 ||
      !space.getArrayItem(0).isNameAndEquals("/ICCBased") ||
      !space.getArrayItem(1).isStream()) {
    return 0;
  }
  const QPDFObjectHandle count = space.getArrayItem(1).getDict().getKey("/N");
  return count.isInteger() ? count.getIntValue() : 0;
}

// Groups composite in their own space: a device space, a CIE-based space, or
// an ICCBased space with one, three, or four components.
bool IsSupportedGroupSpace(const QPDFObjectHandle& group) {
  const QPDFObjectHandle space = group.getKeyIfDict("/CS");
  if (space.isNull() || space.isNameAndEquals("/DeviceRGB") ||
      space.isNameAndEquals("/DeviceGray") ||
      space.isNameAndEquals("/DeviceCMYK")) {
    return true;
  }
  if (space.isArray() && space.getArrayNItems() == 2 &&
      space.getArrayItem(1).isDictionary() &&
      (space.getArrayItem(0).isNameAndEquals("/CalRGB") ||
       space.getArrayItem(0).isNameAndEquals("/CalGray"))) {
    return true;
  }
  const std::int64_t components = IccComponents(space);
  return components == 1 || components == 3 || components == 4;
}

// Blend modes compose on complements in a subtractive group space.
bool IsSubtractiveGroupSpace(const QPDFObjectHandle& space) {
  return space.isNameAndEquals("/DeviceCMYK") || IccComponents(space) == 4;
}

// Whether the blending space of content inside a group is subtractive; a
// group without /CS keeps the space of the enclosing group.
bool SubtractiveGroup(const QPDFObjectHandle& group, bool enclosing) {
  const QPDFObjectHandle space = group.getKeyIfDict("/CS");
  return space.isNull() ? enclosing : IsSubtractiveGroupSpace(space);
}

// The initial state of an annotation appearance (ISO 32000-2, 12.5.5): its
// /Matrix, then the map of the transformed /BBox onto the annotation /Rect,
// with the /BBox clip. Viewers start each appearance from the default state.
GraphicsState AppearanceState(const QPDFObjectHandle& annotation,
                              const QPDFObjectHandle& dictionary,
                              bool page_subtractive) {
  GraphicsState state;
  Matrix matrix{};
  Box bbox{};
  Box rect{};
  Box mapped{};
  bool has_mapped = false;
  const bool readable = ReadMatrix(dictionary.getKey("/Matrix"), &matrix) &&
                        ReadBox(dictionary.getKey("/BBox"), &bbox) &&
                        ReadBox(annotation.getKey("/Rect"), &rect);
  if (readable) {
    for (const auto& [x, y] :
         {std::pair{bbox[0], bbox[1]}, std::pair{bbox[2], bbox[1]},
          std::pair{bbox[0], bbox[3]}, std::pair{bbox[2], bbox[3]}}) {
      Extend(matrix, x, y, &has_mapped, &mapped);
    }
  }
  const double width = mapped[2] - mapped[0];
  const double height = mapped[3] - mapped[1];
  state.geometry_known = readable && width > 0 && height > 0;
  if (state.geometry_known) {
    const double scale_x = (rect[2] - rect[0]) / width;
    const double scale_y = (rect[3] - rect[1]) / height;
    const Matrix fit = {scale_x,
                        0,
                        0,
                        scale_y,
                        rect[0] - (mapped[0] * scale_x),
                        rect[1] - (mapped[1] * scale_y)};
    state.ctm = Compose(matrix, fit);
    state.geometry_known = AllFinite(state.ctm);
  }
  if (state.geometry_known) {
    state.clips.push_back({.matrix = state.ctm, .box = bbox});
  } else {
    state.ctm = kIdentity;
  }
  state.optional = !annotation.getKey("/OC").isNull();
  state.grouped = dictionary.getKey("/Group").isDictionary();
  state.subtractive_group =
      SubtractiveGroup(dictionary.getKey("/Group"), page_subtractive);
  return state;
}

// Interprets the instructions of one invocation in content order.
class ContentInterpreter {
 public:
  // A protected interpreter runs soft-mask content: it records the streams
  // the mask reaches but no color ops, paints, blockers, or skipped images,
  // because mask paints define coverage and are never edited.
  ContentInterpreter(PageContext* context, QPDFObjectHandle resources,
                     std::size_t invocation, ContentKind kind,
                     GraphicsState initial, bool protected_role)
      : context_(context),
        result_(context->result),
        limits_(*context->limits),
        resources_(std::move(resources)),
        invocation_(invocation),
        kind_(kind),
        protected_(protected_role),
        current_(std::move(initial)) {}

  void Run() {
    const Invocation& invocation = result_->invocations[invocation_];
    const std::size_t first = invocation.first_span;
    const std::size_t end = first + invocation.span_count;
    for (std::size_t index = first; index < end; ++index) {
      const std::string& kind = result_->spans[index].kind;
      if (kind == "space" || kind == "comment") continue;
      if (kind == "word" && result_->spans[index].raw == "BI") {
        const std::size_t inline_end = InlineEnd(index, end);
        if (inline_end == index) {
          if (!ReadToken(index)) return;
          continue;
        }
        if (depth_ != 0 || !operands_.empty()) {
          Block("INVALID_CONTENT", index, "inline image follows an operand");
          return;
        }
        instruction_ = context_->instruction++;
        ExecuteInlineImage(index);
        index = inline_end;
        continue;
      }
      if (!ReadToken(index)) return;
    }
    if (!operands_.empty() || depth_ != 0) {
      AddBlocker("INVALID_CONTENT", LevelSpan(),
                 "content ends with unused operands");
    }
  }

  [[nodiscard]] GlyphUse Glyph() const { return glyph_use_; }

 private:
  using Handler = void (ContentInterpreter::*)(const std::string&, std::size_t);

  [[nodiscard]] std::size_t InlineEnd(std::size_t start,
                                      std::size_t end) const {
    for (std::size_t index = start + 1; index < end; ++index) {
      if (result_->spans[index].kind != "inline_image") continue;
      for (++index; index < end; ++index) {
        const LexicalSpan& span = result_->spans[index];
        if (span.kind == "space" || span.kind == "comment") continue;
        return index;
      }
    }
    return start;
  }

  [[nodiscard]] bool InlineStencil(std::size_t start, std::size_t end) const {
    for (std::size_t index = start + 1; index < end; ++index) {
      const LexicalSpan& span = result_->spans[index];
      if (span.kind == "inline_image") break;
      if (span.raw != "/IM" && span.raw != "/ImageMask") continue;
      for (++index; index < end; ++index) {
        const LexicalSpan& value = result_->spans[index];
        if (value.kind == "space" || value.kind == "comment") continue;
        return value.raw == "true";
      }
    }
    return false;
  }

  static const std::unordered_map<std::string, Handler>& Handlers() {
    static const auto* const kHandlers =
        new std::unordered_map<std::string, Handler>{
            {"m", &ContentInterpreter::ExecutePathConstruction},
            {"l", &ContentInterpreter::ExecutePathConstruction},
            {"c", &ContentInterpreter::ExecutePathConstruction},
            {"v", &ContentInterpreter::ExecutePathConstruction},
            {"y", &ContentInterpreter::ExecutePathConstruction},
            {"h", &ContentInterpreter::ExecutePathConstruction},
            {"re", &ContentInterpreter::ExecutePathConstruction},
            {"S", &ContentInterpreter::ExecutePaint},
            {"s", &ContentInterpreter::ExecutePaint},
            {"f", &ContentInterpreter::ExecutePaint},
            {"F", &ContentInterpreter::ExecutePaint},
            {"f*", &ContentInterpreter::ExecutePaint},
            {"B", &ContentInterpreter::ExecutePaint},
            {"B*", &ContentInterpreter::ExecutePaint},
            {"b", &ContentInterpreter::ExecutePaint},
            {"b*", &ContentInterpreter::ExecutePaint},
            {"n", &ContentInterpreter::ExecutePaint},
            {"g", &ContentInterpreter::ExecuteDeviceColor},
            {"G", &ContentInterpreter::ExecuteDeviceColor},
            {"rg", &ContentInterpreter::ExecuteDeviceColor},
            {"RG", &ContentInterpreter::ExecuteDeviceColor},
            {"k", &ContentInterpreter::ExecuteDeviceColor},
            {"K", &ContentInterpreter::ExecuteDeviceColor},
            {"cs", &ContentInterpreter::ExecuteColorSpace},
            {"CS", &ContentInterpreter::ExecuteColorSpace},
            {"sc", &ContentInterpreter::ExecuteColorComponents},
            {"SC", &ContentInterpreter::ExecuteColorComponents},
            {"scn", &ContentInterpreter::ExecuteColorComponents},
            {"SCN", &ContentInterpreter::ExecuteColorComponents},
            {"q", &ContentInterpreter::ExecuteSave},
            {"Q", &ContentInterpreter::ExecuteRestore},
            {"BT", &ContentInterpreter::ExecuteTextObject},
            {"ET", &ContentInterpreter::ExecuteTextObject},
            {"Tf", &ContentInterpreter::ExecuteFont},
            {"Tr", &ContentInterpreter::ExecuteRenderMode},
            {"Tj", &ContentInterpreter::ExecuteShowText},
            {"TJ", &ContentInterpreter::ExecuteShowText},
            {"'", &ContentInterpreter::ExecuteShowText},
            {"\"", &ContentInterpreter::ExecuteShowText},
            {"Do", &ContentInterpreter::ExecuteXObject},
            {"gs", &ContentInterpreter::ExecuteGraphicsState},
            {"sh", &ContentInterpreter::ExecuteShading},
            {"BI", &ContentInterpreter::ExecuteUnsupported},
            {"BX", &ContentInterpreter::ExecuteCompatibility},
            {"EX", &ContentInterpreter::ExecuteCompatibility},
            {"d0", &ContentInterpreter::ExecuteInvalid},
            {"d1", &ContentInterpreter::ExecuteInvalid},
            {"ID", &ContentInterpreter::ExecuteInvalid},
            {"EI", &ContentInterpreter::ExecuteInvalid},
            {"w", &ContentInterpreter::ExecuteStateOnly},
            {"J", &ContentInterpreter::ExecuteStateOnly},
            {"j", &ContentInterpreter::ExecuteStateOnly},
            {"M", &ContentInterpreter::ExecuteStateOnly},
            {"d", &ContentInterpreter::ExecuteStateOnly},
            {"ri", &ContentInterpreter::ExecuteRenderingIntent},
            {"i", &ContentInterpreter::ExecuteStateOnly},
            {"cm", &ContentInterpreter::ExecuteTransform},
            {"Tc", &ContentInterpreter::ExecuteStateOnly},
            {"Tw", &ContentInterpreter::ExecuteStateOnly},
            {"Tz", &ContentInterpreter::ExecuteStateOnly},
            {"TL", &ContentInterpreter::ExecuteStateOnly},
            {"Ts", &ContentInterpreter::ExecuteStateOnly},
            {"Td", &ContentInterpreter::ExecuteStateOnly},
            {"TD", &ContentInterpreter::ExecuteStateOnly},
            {"Tm", &ContentInterpreter::ExecuteStateOnly},
            {"T*", &ContentInterpreter::ExecuteStateOnly},
            {"W", &ContentInterpreter::ExecuteClip},
            {"W*", &ContentInterpreter::ExecuteClip},
            {"MP", &ContentInterpreter::ExecuteStateOnly},
            {"DP", &ContentInterpreter::ExecuteStateOnly},
            {"BMC", &ContentInterpreter::ExecuteMarkedContent},
            {"BDC", &ContentInterpreter::ExecuteMarkedContent},
            {"EMC", &ContentInterpreter::ExecuteMarkedContent},
    };
    return *kHandlers;
  }

  // Returns false when interpretation cannot continue past this token. Nested
  // invocations append spans, so span references do not outlive Execute.
  bool ReadToken(std::size_t index) {
    const std::string kind = result_->spans[index].kind;
    if (kind == "array_open" || kind == "dict_open") {
      if (depth_ == 0) composite_first_ = index;
      if (++depth_ > limits_.max_stack_depth) {
        throw std::runtime_error("RESOURCE_LIMIT: content operand nesting");
      }
      return true;
    }
    if (kind == "array_close" || kind == "dict_close") {
      return CloseComposite(index, kind);
    }
    if (kind == "brace_open" || kind == "brace_close") {
      Block("INVALID_CONTENT", index, "braces are not valid page content");
      return false;
    }
    if (depth_ > 0) {
      if (kind == "word") {
        Block("INVALID_CONTENT", index,
              "operator inside an operand array or dictionary");
        return false;
      }
      return true;
    }
    const std::string raw = result_->spans[index].raw;
    if (kind != "word") {
      PushOperand({.kind = kind,
                   .first_span = index,
                   .value = kind == "name" ? NormalizeName(raw) : raw});
      return true;
    }
    instruction_ = context_->instruction++;
    Execute(raw, index);
    operands_.clear();
    return true;
  }

  bool CloseComposite(std::size_t index, const std::string& kind) {
    if (depth_ == 0) {
      Block("INVALID_CONTENT", index, "unbalanced array or dictionary");
      return false;
    }
    if (--depth_ == 0) {
      PushOperand({.kind = kind == "array_close" ? "array" : "dict",
                   .first_span = composite_first_,
                   .value = ""});
    }
    return true;
  }

  void PushOperand(Operand operand) {
    if (operands_.size() >= limits_.max_operands) {
      throw std::runtime_error("RESOURCE_LIMIT: content operands");
    }
    operands_.push_back(std::move(operand));
  }

  void AddBlocker(const std::string& code, std::int64_t span,
                  const std::string& message, bool allow_protected = false) {
    if (protected_ && !allow_protected) return;
    ++result_->blocker_count;
    if (result_->blockers.size() < kMaxRecordedBlockers) {
      result_->blockers.push_back(
          {.code = code, .span = span, .message = message});
    }
  }

  void Block(const std::string& code, std::size_t span,
             const std::string& message) {
    AddBlocker(code, static_cast<std::int64_t>(span), message);
  }

  void BlockStructuralCycle(std::size_t span, const std::string& message) {
    AddBlocker("INVALID_CONTENT", static_cast<std::int64_t>(span), message,
               true);
  }

  // The span that locates a condition of the whole invocation: the Do or
  // text-show operator that invoked it, or none for the page.
  [[nodiscard]] std::int64_t LevelSpan() const {
    return result_->invocations[invocation_].caller_span;
  }

  [[nodiscard]] QPDFObjectHandle Lookup(const std::string& category,
                                        const std::string& name) const {
    const QPDFObjectHandle dictionary = resources_.getKeyIfDict(category);
    if (!dictionary.isDictionary() || !dictionary.hasKey(name)) {
      return QPDFObjectHandle::newNull();
    }
    return dictionary.getKey(name);
  }

  // A single-operand name, or an empty string after blocking the instruction.
  std::string NameOperand(std::size_t operator_span,
                          const std::string& message) {
    if (operands_.size() != 1 || operands_[0].kind != "name") {
      Block("INVALID_CONTENT", operator_span, message);
      return "";
    }
    return operands_[0].value;
  }

  [[nodiscard]] SpaceInfo ResolveSpace(const std::string& name) const {
    SpaceInfo device = DeviceSpace(name);
    if (!device.family.empty()) return device;
    const QPDFObjectHandle value = Lookup("/ColorSpace", name);
    if (value.isNull()) {
      return {.family = "Missing", .components = 0, .code = "MISSING_RESOURCE"};
    }
    if (value.isName()) {
      device = DeviceSpace(value.getName());
      return device.family.empty() ? UnsupportedSpace("Unknown") : device;
    }
    if (!value.isArray() || value.getArrayNItems() == 0 ||
        !value.getArrayItem(0).isName()) {
      return UnsupportedSpace("Unknown");
    }
    const std::string family = value.getArrayItem(0).getName();
    if (family == "/Pattern") return PatternSpace(value);
    if (family == "/Indexed") return IndexedSpace(value);
    if (family == "/Separation" || family == "/DeviceN") {
      return ColorantSpace(family, value);
    }
    return BaseSpace(value);
  }

  [[nodiscard]] bool HasNumbers(std::size_t count) const {
    return operands_.size() == count &&
           std::ranges::all_of(operands_, IsNumber);
  }

  [[nodiscard]] std::size_t FirstSpan(std::size_t operator_span) const {
    return operands_.empty() ? operator_span : operands_.front().first_span;
  }

  [[nodiscard]] std::int64_t NextColorOpIndex() const {
    return static_cast<std::int64_t>(result_->color_ops.size());
  }

  void AddColorOp(const std::string& target, const std::string& op,
                  const ColorState& state, const std::string& resource,
                  std::size_t operator_span) {
    if (protected_) return;
    std::vector<std::size_t> operand_spans;
    operand_spans.reserve(operands_.size());
    for (const Operand& operand : operands_) {
      operand_spans.push_back(operand.first_span);
    }
    result_->color_ops.push_back(
        {.instruction = instruction_,
         .target = target,
         .op = op,
         .family = state.family,
         .resource = resource,
         .operand_spans = std::move(operand_spans),
         .first_span = FirstSpan(operator_span),
         .operator_span = operator_span,
         .space_source = state.space_source,
         .invocation = invocation_,
         .profile_object = state.profile.getObj(),
         .profile_generation = state.profile.getGen()});
  }

  // Records a paint. Inside a glyph, channels that use the showing text's
  // colors belong to the text paint, and a paint with no other channel is
  // recorded only there.
  void RecordPaint(const std::string& kind, bool uses_fill, bool uses_stroke,
                   std::size_t start_span, std::size_t operator_span,
                   bool has_bbox, const Box& bbox) {
    TrackGlyphBounds(has_bbox, bbox);
    const bool inherited_fill =
        uses_fill && current_.fill.color_source == kInheritedColor;
    const bool inherited_stroke =
        uses_stroke && current_.stroke.color_source == kInheritedColor;
    glyph_use_.inherits_fill = glyph_use_.inherits_fill || inherited_fill;
    glyph_use_.inherits_stroke = glyph_use_.inherits_stroke || inherited_stroke;
    glyph_use_.inherited_transfer_function =
        glyph_use_.inherited_transfer_function ||
        ((inherited_fill || inherited_stroke) && current_.transfer_function);
    // A glyph paint in the showing text's color is recorded with the text
    // paint, whose intent the services layer checks.
    if ((inherited_fill || inherited_stroke) &&
        current_.intent != "RelativeColorimetric") {
      Block("UNSUPPORTED_COLOR_SPACE", operator_span,
            "glyph sets a rendering intent for the text color");
    }
    if (protected_ || ((!uses_fill || inherited_fill) &&
                       (!uses_stroke || inherited_stroke))) {
      return;
    }
    const bool text = kind == "text" || kind == "type3_text";
    result_->paints.push_back(
        {.instruction = instruction_,
         .kind = kind,
         .render_mode = text ? current_.render_mode : -1,
         .intent = current_.intent,
         .fill_overprint = current_.fill_overprint,
         .stroke_overprint = current_.stroke_overprint,
         .transfer_function = current_.transfer_function,
         .uses_fill = uses_fill,
         .uses_stroke = uses_stroke,
         .fill_source = current_.fill.color_source,
         .stroke_source = current_.stroke.color_source,
         .start_span = start_span,
         .operator_span = operator_span,
         .invocation = invocation_,
         .has_bbox = has_bbox && AllFinite(bbox),
         .bbox = has_bbox && AllFinite(bbox) ? bbox : Box{}});
    // A pattern fill is never a provable solid background.
    RecordCandidate(kind == "path_fill" && current_.fill.family != "Pattern",
                    static_cast<std::int64_t>(result_->paints.size() - 1));
  }

  void TrackGlyphBounds(bool has_bbox, const Box& bbox) {
    if (kind_ != ContentKind::kGlyph || protected_) return;
    if (!has_bbox || !AllFinite(bbox)) {
      glyph_use_.bounds_known = false;
      return;
    }
    if (!glyph_use_.has_bounds) {
      glyph_use_.bounds = bbox;
      glyph_use_.has_bounds = true;
      return;
    }
    Box& bounds = glyph_use_.bounds;
    bounds = {std::min(bounds[0], bbox[0]), std::min(bounds[1], bbox[1]),
              std::max(bounds[2], bbox[2]), std::max(bounds[3], bbox[3])};
  }

  // Records a paint, then runs the patterns its channels use.
  void AddPaint(const std::string& kind, bool uses_fill, bool uses_stroke,
                std::size_t start_span, std::size_t operator_span,
                bool has_bbox = false, const Box& bbox = {}) {
    RecordPaint(kind, uses_fill, uses_stroke, start_span, operator_span,
                has_bbox, bbox);
    // Copies: running a cell appends spans and can reallocate state.
    const ColorState fill = current_.fill;
    const ColorState stroke = current_.stroke;
    if (uses_fill && fill.family == "Pattern" && fill.supported) {
      RunPattern(fill, operator_span);
    }
    if (uses_stroke && stroke.family == "Pattern" && stroke.supported) {
      RunPattern(stroke, operator_span);
    }
  }

  [[nodiscard]] bool Optional() const {
    return current_.optional ||
           std::ranges::any_of(marked_optional_, [](bool v) { return v; });
  }

  [[nodiscard]] bool CanvasCoverEligible() const {
    return !current_.clipped && current_.clips.empty() && !Optional() &&
           !current_.grouped && !current_.blended;
  }

  // Records the first visible mark of the page as its background candidate.
  void RecordCandidate(bool path_fill, std::int64_t paint) {
    BackgroundCandidate& candidate = result_->background;
    // Annotations draw above the page, so they never show its background.
    if (candidate.kind != "none" || context_->annotations) return;
    const bool fill = path_fill && kind_ != ContentKind::kGlyph;
    candidate.kind = fill ? "path_fill" : "other";
    candidate.paint = fill ? paint : -1;
    candidate.single_rect =
        fill && path_valid_ && path_rects_ == 1 && path_other_ops_ == 0;
    candidate.rect = candidate.single_rect ? path_rect_ : Box{};
    candidate.clipped = current_.clipped;
    // A blended fill composites with the viewer canvas, so it cannot replace
    // it.
    candidate.transparent =
        current_.fill_alpha < 1.0 || current_.soft_mask || current_.blended;
    candidate.optional = Optional();
    candidate.grouped = current_.grouped;
    // Matrices, boxes, and rect operands are finite once read.
    candidate.geometry_known = current_.geometry_known &&
                               kind_ != ContentKind::kGlyph &&
                               (!fill || path_valid_);
    if (candidate.geometry_known) {
      candidate.ctm = current_.ctm;
      candidate.clips = current_.clips;
    } else {
      candidate.single_rect = false;
      candidate.rect = Box{};
    }
  }

  void Execute(const std::string& op, std::size_t operator_span) {
    if (kind_ == ContentKind::kGlyph && glyph_mode_ == GlyphMode::kUnknown) {
      if (op == "d0" || op == "d1") {
        ExecuteGlyphMetrics(op, operator_span);
        return;
      }
      glyph_mode_ = GlyphMode::kColored;
      Block("INVALID_CONTENT", operator_span,
            "glyph description does not start with d0 or d1");
    }
    const auto& handlers = Handlers();
    const auto handler = handlers.find(op);
    if (handler != handlers.end()) {
      (this->*(handler->second))(op, operator_span);
    } else if (compatibility_depth_ == 0) {
      Block("UNSUPPORTED_OPERATOR", operator_span, "unknown operator");
    }
  }

  void ExecuteStateOnly(const std::string& op, std::size_t /*operator_span*/) {
    if (op == "w" || op == "M") {
      std::array<double, 1> value{};
      if (!OperandNumbers(&value) || value[0] < (op == "M" ? 1.0 : 0.0)) {
        current_.stroke_geometry_known = false;
      } else if (op == "w") {
        current_.line_width = value[0];
      } else {
        current_.miter_limit = value[0];
      }
    } else if (op == "Tm") {
      if (!OperandNumbers(&text_matrix_)) text_geometry_known_ = false;
    } else if (op == "Tz") {
      std::array<double, 1> value{};
      if (!OperandNumbers(&value)) {
        text_geometry_known_ = false;
      } else {
        current_.horizontal_scale = value[0] / 100.0;
      }
    }
  }

  // Tracks ri; other operands leave the intent unchanged.
  void ExecuteRenderingIntent(const std::string& /*op*/,
                              std::size_t /*operator_span*/) {
    if (operands_.size() == 1 && operands_[0].kind == "name") {
      current_.intent = IntentName(operands_[0].value);
    }
  }

  // Reads the numeric operands of the current instruction.
  template <std::size_t N>
  bool OperandNumbers(std::array<double, N>* values) const {
    if (!HasNumbers(N)) return false;
    for (std::size_t i = 0; i < N; ++i) {
      // qpdf throws on integers beyond 64 bits; read every operand as a real.
      const Operand& operand = operands_[i];
      const std::string real =
          operand.kind == "integer" ? operand.value + ".0" : operand.value;
      (*values)[i] = QPDFObjectHandle::parse(real).getNumericValue();
    }
    return AllFinite(*values);
  }

  void ExecuteTransform(const std::string& /*op*/,
                        std::size_t /*operator_span*/) {
    Matrix matrix{};
    if (!OperandNumbers(&matrix)) {
      current_.geometry_known = false;
      return;
    }
    const Matrix ctm = Compose(matrix, current_.ctm);
    if (!AllFinite(ctm)) {
      current_.geometry_known = false;
      return;
    }
    current_.ctm = ctm;
  }

  // The clipping path takes effect after the next painting operator.
  void ExecuteClip(const std::string& /*op*/, std::size_t /*operator_span*/) {
    pending_clip_ = true;
  }

  void ExecuteMarkedContent(const std::string& op,
                            std::size_t /*operator_span*/) {
    if (op == "EMC") {
      if (!marked_optional_.empty()) marked_optional_.pop_back();
      return;
    }
    marked_optional_.push_back(op == "BDC" && !operands_.empty() &&
                               operands_[0].kind == "name" &&
                               operands_[0].value == "/OC");
  }

  // Applies d0 (colored glyph) or d1 (uncolored glyph) metrics.
  void ExecuteGlyphMetrics(const std::string& op, std::size_t operator_span) {
    const bool colored = op == "d0";
    glyph_mode_ = colored ? GlyphMode::kColored : GlyphMode::kUncolored;
    if (!HasNumbers(colored ? 2 : 6)) {
      Block("INVALID_CONTENT", operator_span, "invalid glyph metrics");
    }
  }

  // Returns true after blocking a color operator that the glyph cannot use.
  bool BlockGlyphColor(std::size_t operator_span) {
    if (glyph_mode_ != GlyphMode::kUncolored) return false;
    Block("UNSUPPORTED_TYPE3_FONT", operator_span,
          "color operator in an uncolored glyph");
    return true;
  }

  void ExecutePathConstruction(const std::string& op,
                               std::size_t operator_span) {
    if (!in_path_) {
      in_path_ = true;
      path_start_ = FirstSpan(operator_span);
      ResetPath();
      path_valid_ = true;
    }
    if (op == "re") {
      ++path_rects_;
      Box rect{};
      if (!OperandNumbers(&rect)) {
        path_valid_ = false;
        return;
      }
      path_rect_ = rect;
      const auto [x, y, width, height] = rect;
      for (const auto& [px, py] :
           {std::pair{x, y}, std::pair{x + width, y}, std::pair{x, y + height},
            std::pair{x + width, y + height}}) {
        Extend(current_.ctm, px, py, &path_has_box_, &path_box_);
      }
      return;
    }
    ++path_other_ops_;
    if (op == "h") return;
    std::array<double, 6> points{};
    bool read = false;
    std::size_t count = 2;
    if (op == "c") {
      count = 6;
      read = OperandNumbers(&points);
    } else if (op == "v" || op == "y") {
      count = 4;
      std::array<double, 4> four{};
      read = OperandNumbers(&four);
      std::ranges::copy(four, points.begin());
    } else {
      std::array<double, 2> two{};
      read = OperandNumbers(&two);
      std::ranges::copy(two, points.begin());
    }
    if (!read) {
      path_valid_ = false;
      return;
    }
    for (std::size_t i = 0; i < count; i += 2) {
      Extend(current_.ctm, points[i], points[i + 1], &path_has_box_,
             &path_box_);
    }
  }

  void ResetPath() {
    path_valid_ = false;
    path_has_box_ = false;
    path_rects_ = 0;
    path_other_ops_ = 0;
  }

  void ExecutePaint(const std::string& op, std::size_t operator_span) {
    const std::size_t start = in_path_ ? path_start_ : FirstSpan(operator_span);
    bool has_bbox =
        in_path_ && path_valid_ && path_has_box_ && current_.geometry_known;
    const bool clip_has_bbox = has_bbox;
    Box paint_box = path_box_;
    if (!in_path_) ResetPath();
    in_path_ = false;
    if (op == "n") {
      ApplyPendingClip(has_bbox);
      return;
    }
    const bool fill = op != "S" && op != "s";
    const bool stroke = op != "f" && op != "F" && op != "f*";
    std::string kind = "path_fill_stroke";
    if (!stroke) {
      kind = "path_fill";
    } else if (!fill) {
      kind = "path_stroke";
    }
    if (stroke) {
      const double radius =
          current_.line_width *
          std::max(std::numbers::sqrt2, current_.miter_limit) / 2.0;
      const double dx = radius * std::hypot(current_.ctm[0], current_.ctm[2]);
      const double dy = radius * std::hypot(current_.ctm[1], current_.ctm[3]);
      has_bbox = has_bbox && current_.stroke_geometry_known &&
                 current_.line_width > 0 && std::isfinite(dx) &&
                 std::isfinite(dy);
      if (has_bbox) {
        paint_box = {paint_box[0] - dx, paint_box[1] - dy, paint_box[2] + dx,
                     paint_box[3] + dy};
      }
    }
    AddPaint(kind, fill, stroke, start, operator_span, has_bbox, paint_box);
    ApplyPendingClip(clip_has_bbox);
  }

  // Intersects the clip bounds with a box; an empty result stays degenerate.
  static void NarrowClip(GraphicsState* state, const Box& box) {
    Box& clip = state->clip_box;
    if (!state->clip_known) {
      clip = box;
      state->clip_known = true;
      return;
    }
    clip[0] = std::max(clip[0], box[0]);
    clip[1] = std::max(clip[1], box[1]);
    clip[2] = std::max(clip[0], std::min(clip[2], box[2]));
    clip[3] = std::max(clip[1], std::min(clip[3], box[3]));
  }

  void ApplyPendingClip(bool path_bounded) {
    if (pending_clip_) {
      current_.clipped = true;
      if (path_bounded && AllFinite(path_box_)) {
        NarrowClip(&current_, path_box_);
      }
    }
    pending_clip_ = false;
  }

  ColorState& TargetState(const std::string& op) {
    return std::isupper(static_cast<unsigned char>(op.front())) != 0
               ? current_.stroke
               : current_.fill;
  }

  static std::string TargetName(const std::string& op) {
    return std::isupper(static_cast<unsigned char>(op.front())) != 0 ? "stroke"
                                                                     : "fill";
  }

  // Applies g, rg, k, and their stroking forms.
  void ExecuteDeviceColor(const std::string& op, std::size_t operator_span) {
    if (BlockGlyphColor(operator_span)) return;
    const SpaceInfo space = DeviceOperatorSpace(Lowercase(op));
    if (!HasNumbers(space.components)) {
      Block("INVALID_CONTENT", operator_span, "invalid color operands");
      return;
    }
    // Device spaces always resolve; the services layer finds CMYK profiles.
    const std::int64_t index = NextColorOpIndex();
    ColorState& state = TargetState(op);
    state = {.family = space.family,
             .components = space.components,
             .supported = true,
             .space_source = index,
             .color_source = index};
    AddColorOp(TargetName(op), op, state, "", operator_span);
  }

  // Applies cs and CS, which also reset the color to the space's initial one.
  void ExecuteColorSpace(const std::string& op, std::size_t operator_span) {
    if (BlockGlyphColor(operator_span)) return;
    const std::string name =
        NameOperand(operator_span, "invalid color space operand");
    if (name.empty()) return;
    const SpaceInfo space = ResolveSpace(name);
    if (!space.code.empty()) {
      Block(space.code, operator_span,
            "unsupported color space " + space.family);
    }
    const std::int64_t index = NextColorOpIndex();
    ColorState& state = TargetState(op);
    state = {.family = space.family,
             .components = space.components,
             .supported = space.code.empty(),
             .space_source = index,
             .color_source = index,
             .profile = space.profile};
    AddColorOp(TargetName(op), op, state, name, operator_span);
  }

  // Applies sc, scn, SC, and SCN in the current color space.
  void ExecuteColorComponents(const std::string& op,
                              std::size_t operator_span) {
    if (BlockGlyphColor(operator_span)) return;
    ColorState& state = TargetState(op);
    if (state.family == "Pattern" && state.supported) {
      ExecutePatternColor(op, operator_span, state);
      return;
    }
    if (!operands_.empty() && operands_.back().kind == "name") {
      Block("UNSUPPORTED_PATTERN", operator_span, "pattern color");
      return;
    }
    if (state.space_source == kInheritedColor) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "glyph color uses the text color space");
      return;
    }
    if (state.supported && !HasNumbers(state.components)) {
      Block("INVALID_CONTENT", operator_span, "invalid color operands");
      return;
    }
    state.color_source = NextColorOpIndex();
    AddColorOp(TargetName(op), op, state, "", operator_span);
  }

  // Applies scn or SCN in a Pattern space: the base components of an
  // uncolored pattern, then the name of a tiling pattern.
  void ExecutePatternColor(const std::string& op, std::size_t operator_span,
                           ColorState& state) {
    const std::size_t components = state.components;
    if (operands_.size() != components + 1 || operands_.back().kind != "name" ||
        !std::all_of(operands_.begin(), operands_.end() - 1, IsNumber)) {
      Block("INVALID_CONTENT", operator_span, "invalid pattern operands");
      return;
    }
    const std::string name = operands_.back().value;
    const QPDFObjectHandle pattern = Lookup("/Pattern", name);
    if (!pattern.isDictionary() && !pattern.isStream()) {
      Block("MISSING_RESOURCE", operator_span, "missing pattern resource");
      return;
    }
    const QPDFObjectHandle dictionary =
        pattern.isStream() ? pattern.getDict() : pattern;
    if (IntegerEquals(dictionary.getKey("/PatternType"), 2)) {
      const QPDFObjectHandle shading = dictionary.getKey("/Shading");
      if (components != 0 || (!shading.isDictionary() && !shading.isStream())) {
        Block("INVALID_CONTENT", operator_span, "invalid shading pattern");
        return;
      }
      state.color_source = NextColorOpIndex();
      state.pattern = pattern;
      state.pattern_name = name;
      state.pattern_colored = true;
      AddColorOp(TargetName(op), op, state, name, operator_span);
      return;
    }
    const QPDFObjectHandle paint = dictionary.getKey("/PaintType");
    const bool colored = IntegerEquals(paint, 1);
    if (!pattern.isStream() ||
        !IntegerEquals(dictionary.getKey("/PatternType"), 1) ||
        (!colored && !IntegerEquals(paint, 2)) ||
        colored != (components == 0)) {
      Block("INVALID_CONTENT", operator_span,
            "pattern does not match its color space");
      return;
    }
    state.color_source = NextColorOpIndex();
    state.pattern = pattern;
    state.pattern_name = name;
    state.pattern_colored = colored;
    AddColorOp(TargetName(op), op, state, name, operator_span);
  }

  // Runs the cell of a tiling pattern that a paint uses, once per pattern in
  // each invocation. The pattern matrix is not modeled, so cell geometry is
  // unknown. Uncolored cells define coverage only and run protected.
  void RunPattern(const ColorState& color, std::size_t operator_span) {
    if (color.pattern.isDictionary() || color.pattern.isStream()) {
      const QPDFObjectHandle dictionary =
          color.pattern.isStream() ? color.pattern.getDict() : color.pattern;
      if (IntegerEquals(dictionary.getKey("/PatternType"), 2)) {
        RecordShading("pattern", color.pattern_name,
                      dictionary.getKey("/Shading"), color.pattern,
                      operator_span);
        return;
      }
    }
    if (!color.pattern.isStream()) {
      Block("INVALID_CONTENT", operator_span, "paint uses no pattern");
      return;
    }
    if (kind_ == ContentKind::kGlyph) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "pattern inside a Type 3 glyph");
      return;
    }
    const QPDFObjGen id = color.pattern.getObjGen();
    if (std::ranges::find(context_->active_forms, id) !=
            context_->active_forms.end() ||
        !context_->patterns
             .insert({id, invocation_, current_.transfer_function})
             .second) {
      return;
    }
    GraphicsState initial;
    initial.geometry_known = false;
    initial.optional = Optional();
    initial.transfer_function = current_.transfer_function;
    RunForm(color.pattern_colored ? "pattern" : "uncolored_pattern",
            color.pattern_name, color.pattern, operator_span, initial,
            protected_ || !color.pattern_colored);
  }

  void ExecuteSave(const std::string& /*op*/, std::size_t /*operator_span*/) {
    if (stack_.size() >= limits_.max_stack_depth) {
      throw std::runtime_error("RESOURCE_LIMIT: graphics state depth");
    }
    stack_.push_back(current_);
  }

  void ExecuteRestore(const std::string& /*op*/, std::size_t operator_span) {
    if (stack_.empty()) {
      Block("INVALID_CONTENT", operator_span, "unbalanced Q");
      return;
    }
    current_ = stack_.back();
    stack_.pop_back();
  }

  void ExecuteTextObject(const std::string& op, std::size_t operator_span) {
    const bool begin = op == "BT";
    if (begin == in_text_) {
      Block("INVALID_CONTENT", operator_span,
            begin ? "nested BT" : "ET without BT");
    }
    in_text_ = begin;
    if (begin) {
      text_matrix_ = kIdentity;
      text_geometry_known_ = true;
    }
    // Text shown in modes 4 to 7 adds to the clipping path at ET.
    if (!begin && text_clip_) current_.clipped = true;
    text_clip_ = false;
  }

  void ExecuteFont(const std::string& /*op*/, std::size_t operator_span) {
    if (operands_.size() != 2 || operands_[0].kind != "name" ||
        !IsNumber(operands_[1])) {
      Block("INVALID_CONTENT", operator_span, "invalid font operands");
      return;
    }
    const QPDFObjectHandle font = Lookup("/Font", operands_[0].value);
    const Operand& size_operand = operands_[1];
    const std::string real = size_operand.kind == "integer"
                                 ? size_operand.value + ".0"
                                 : size_operand.value;
    current_.font_size = QPDFObjectHandle::parse(real).getNumericValue();
    if (!font.isDictionary()) {
      // Viewers substitute a simple font; the text color still applies.
      SelectFont(QPDFObjectHandle::newNull());
      return;
    }
    SelectFont(font);
  }

  void SelectFont(const QPDFObjectHandle& font) {
    current_.type3_font = font.isDictionary() &&
                          font.getKey("/Subtype").isNameAndEquals("/Type3");
    current_.font = font;
  }

  void ExecuteRenderMode(const std::string& /*op*/, std::size_t operator_span) {
    const bool valid =
        operands_.size() == 1 && operands_[0].kind == "integer" &&
        operands_[0].value.size() == 1 && operands_[0].value[0] >= '0' &&
        operands_[0].value[0] <= '7';
    if (!valid) {
      Block("INVALID_CONTENT", operator_span, "invalid text rendering mode");
      return;
    }
    current_.render_mode = operands_[0].value[0] - '0';
  }

  void ExecuteShowText(const std::string& op, std::size_t operator_span) {
    if (kind_ == ContentKind::kGlyph) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "text inside a Type 3 glyph");
      return;
    }
    if (!in_text_) {
      Block("INVALID_CONTENT", operator_span, "text shown outside BT/ET");
    }
    std::string codes;
    if (!ShownCodes(op, operator_span, &codes) || codes.empty()) return;
    if (current_.render_mode >= 4) text_clip_ = true;
    if (current_.type3_font) {
      ShowType3(codes, operator_span);
      return;
    }
    if (current_.render_mode != 3 && current_.render_mode != 7 && !protected_) {
      RecordTextCoverage(operator_span);
    }
    const int mode = current_.render_mode;
    const bool fill = mode == 0 || mode == 2 || mode == 4 || mode == 6;
    const bool stroke = mode == 1 || mode == 2 || mode == 5 || mode == 6;
    if (fill || stroke) {
      AddPaint("text", fill, stroke, FirstSpan(operator_span), operator_span);
    }
  }

  static bool ReadFontGeometry(QPDFObjectHandle font, Box* font_box,
                               Matrix* font_matrix) {
    if (font.isDictionary() &&
        font.getKey("/Subtype").isNameAndEquals("/Type0")) {
      const QPDFObjectHandle encoding = font.getKey("/Encoding");
      const QPDFObjectHandle descendants = font.getKey("/DescendantFonts");
      if (!encoding.isName() || !encoding.getName().ends_with("-H") ||
          !descendants.isArray() || descendants.getArrayNItems() != 1) {
        font = QPDFObjectHandle::newNull();
      } else {
        font = descendants.getArrayItem(0);
      }
    }
    const QPDFObjectHandle descriptor = font.isDictionary()
                                            ? font.getKey("/FontDescriptor")
                                            : QPDFObjectHandle::newNull();
    QPDFObjectHandle box_object = QPDFObjectHandle::newNull();
    if (font.isDictionary() &&
        font.getKey("/Subtype").isNameAndEquals("/Type3")) {
      box_object = font.getKey("/FontBBox");
    } else if (descriptor.isDictionary()) {
      box_object = descriptor.getKey("/FontBBox");
    }
    bool known = font.isDictionary() && ReadBox(box_object, font_box);
    if (!known && font.isDictionary()) {
      const QPDFObjectHandle base = font.getKey("/BaseFont");
      static const std::set<std::string> kCoreFonts = {"/Courier",
                                                       "/Courier-Bold",
                                                       "/Courier-Oblique",
                                                       "/Courier-BoldOblique",
                                                       "/Helvetica",
                                                       "/Helvetica-Bold",
                                                       "/Helvetica-Oblique",
                                                       "/Helvetica-BoldOblique",
                                                       "/Times-Roman",
                                                       "/Times-Bold",
                                                       "/Times-Italic",
                                                       "/Times-BoldItalic",
                                                       "/Symbol",
                                                       "/ZapfDingbats"};
      if (base.isName() && kCoreFonts.contains(base.getName())) {
        *font_box = {-2000, -2000, 2000, 2000};
        known = true;
      }
    }
    *font_matrix = {0.001, 0, 0, 0.001, 0, 0};
    if (font.isDictionary() &&
        font.getKey("/Subtype").isNameAndEquals("/Type3")) {
      known = known && font.hasKey("/FontMatrix") &&
              ReadMatrix(font.getKey("/FontMatrix"), font_matrix);
    }
    return known;
  }

  void RecordTextCoverage(std::size_t operator_span,
                          bool glyph_bounds_known = true) {
    std::string axis = "unknown";
    double extent = 0.0;
    Box font_box{};
    Matrix font_matrix{};
    const bool known = ReadFontGeometry(current_.font, &font_box, &font_matrix);
    const bool stroked_text =
        current_.render_mode == 1 || current_.render_mode == 2 ||
        current_.render_mode == 5 || current_.render_mode == 6;
    if (known && glyph_bounds_known && !stroked_text && text_geometry_known_ &&
        current_.geometry_known && std::isfinite(current_.font_size) &&
        std::isfinite(current_.horizontal_scale)) {
      const Matrix scale = {current_.font_size * current_.horizontal_scale,
                            0,
                            0,
                            current_.font_size,
                            0,
                            0};
      const Matrix matrix = Compose(
          Compose(Compose(font_matrix, scale), text_matrix_), current_.ctm);
      bool has_box = false;
      Box bounds{};
      for (const auto& [x, y] : {std::pair{font_box[0], font_box[1]},
                                 std::pair{font_box[2], font_box[1]},
                                 std::pair{font_box[2], font_box[3]},
                                 std::pair{font_box[0], font_box[3]}}) {
        Extend(matrix, x, y, &has_box, &bounds);
      }
      if (AllFinite(matrix) && AllFinite(bounds)) {
        if (matrix[1] == 0 && bounds[3] > bounds[1]) {
          axis = "y";
          extent = bounds[3] - bounds[1];
        } else if (matrix[0] == 0 && bounds[2] > bounds[0]) {
          axis = "x";
          extent = bounds[2] - bounds[0];
        }
      }
    }
    result_->text_coverage.push_back({.operator_span = operator_span,
                                      .invocation = invocation_,
                                      .axis = axis,
                                      .extent = extent});
  }

  // The single-byte codes that a text-show operator shows, or false after
  // blocking invalid operands.
  bool ShownCodes(const std::string& op, std::size_t operator_span,
                  std::string* codes) {
    const bool spaced = op == "\"";
    const std::size_t count = spaced ? 3 : 1;
    const std::string kind = op == "TJ" ? "array" : "string";
    if (operands_.size() != count || operands_.back().kind != kind) {
      Block("INVALID_CONTENT", operator_span, "invalid text operands");
      return false;
    }
    for (std::size_t index = operands_.back().first_span; index < operator_span;
         ++index) {
      const LexicalSpan& span = result_->spans[index];
      if (span.kind == "string") codes->append(StringValue(span.raw));
    }
    return true;
  }

  // Runs the glyph descriptions a Type 3 text-show uses, then records the
  // text paint for the glyph paints that use the text's colors.
  void ShowType3(const std::string& codes, std::size_t operator_span) {
    if (current_.render_mode != 0) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "Type 3 text rendering mode is not qualified");
      return;
    }
    const QPDFObjectHandle font = current_.font;
    const std::map<int, std::string> names = DifferenceNames(font);
    const QPDFObjectHandle procs = font.getKeyIfDict("/CharProcs");
    GlyphUse use;
    Box font_box{};
    const bool font_box_known = ReadBox(font.getKey("/FontBBox"), &font_box);
    bool glyph_bounds_known = font_box_known;
    bool glyph_paints = false;
    std::set<unsigned char> seen;
    for (const char character : codes) {
      const auto code = static_cast<unsigned char>(character);
      if (!seen.insert(code).second) continue;
      const auto name = names.find(code);
      if (name == names.end()) {
        Block("UNSUPPORTED_TYPE3_FONT", operator_span,
              "glyph code has no Differences name");
        return;
      }
      const QPDFObjectHandle proc = procs.getKeyIfDict(name->second);
      if (!proc.isStream()) {
        Block("MISSING_RESOURCE", operator_span, "missing Type 3 glyph");
        return;
      }
      const GlyphUse glyph = RunGlyph(proc, name->second, font, operator_span);
      glyph_paints = glyph_paints || glyph.has_bounds || !glyph.bounds_known;
      use.inherits_fill = use.inherits_fill || glyph.inherits_fill;
      use.inherits_stroke = use.inherits_stroke || glyph.inherits_stroke;
      use.inherited_transfer_function =
          use.inherited_transfer_function || glyph.inherited_transfer_function;
      glyph_bounds_known =
          glyph_bounds_known && glyph.bounds_known &&
          (!glyph.has_bounds ||
           (glyph.bounds[0] >= font_box[0] && glyph.bounds[1] >= font_box[1] &&
            glyph.bounds[2] <= font_box[2] && glyph.bounds[3] <= font_box[3]));
    }
    if (!protected_ && glyph_paints) {
      RecordTextCoverage(operator_span, glyph_bounds_known);
    }
    if (use.inherits_fill || use.inherits_stroke) {
      const bool previous = current_.transfer_function;
      current_.transfer_function = use.inherited_transfer_function;
      AddPaint("type3_text", use.inherits_fill, use.inherits_stroke,
               FirstSpan(operator_span), operator_span);
      current_.transfer_function = previous;
    }
  }

  GlyphUse RunGlyph(const QPDFObjectHandle& proc, const std::string& name,
                    const QPDFObjectHandle& font, std::size_t operator_span) {
    const auto key = std::make_tuple(proc.getObjGen(), invocation_,
                                     context_->FontIdentity(font), protected_,
                                     current_.transfer_function);
    const auto cached = context_->glyphs.find(key);
    if (cached != context_->glyphs.end()) return cached->second;
    QPDFObjectHandle resources = font.getKey("/Resources");
    if (!resources.isDictionary()) resources = resources_;
    const std::size_t invocation =
        BeginInvocation("type3_glyph", proc, name, operator_span);
    GraphicsState initial = GlyphState();
    initial.transfer_function = current_.transfer_function;
    ContentInterpreter glyph(context_, resources, invocation,
                             ContentKind::kGlyph, initial, protected_);
    glyph.Run();
    context_->glyphs.emplace(key, glyph.Glyph());
    return glyph.Glyph();
  }

  // Decodes and scans an invoked stream into a new invocation record.
  std::size_t BeginInvocation(const std::string& kind,
                              const QPDFObjectHandle& stream,
                              const std::string& name,
                              std::size_t operator_span) {
    const std::size_t depth = result_->invocations[invocation_].depth + 1;
    if (depth > limits_.max_form_depth) {
      throw std::runtime_error("RESOURCE_LIMIT: Form nesting");
    }
    if (result_->invocations.size() >= limits_.max_invocations) {
      throw std::runtime_error("RESOURCE_LIMIT: content invocations");
    }
    const std::string decoded = DecodeStream(
        stream, limits_.max_decoded_bytes - context_->decoded_bytes);
    context_->decoded_bytes += decoded.size();
    const std::size_t first = result_->spans.size();
    if (first >= limits_.max_tokens) {
      throw std::runtime_error("RESOURCE_LIMIT: content tokens");
    }
    const QPDFObjGen id = stream.getObjGen();
    std::vector<LexicalSpan> spans =
        ScanForInterpretation(decoded,
                              {{.object_number = id.getObj(),
                                .generation = id.getGen(),
                                .start = 0,
                                .end = decoded.size()}},
                              limits_.max_tokens - first);
    const std::size_t count = spans.size();
    result_->spans.insert(result_->spans.end(),
                          std::make_move_iterator(spans.begin()),
                          std::make_move_iterator(spans.end()));
    result_->invocations.push_back(
        {.kind = kind,
         .parent = static_cast<std::int64_t>(invocation_),
         .object_number = id.getObj(),
         .generation = id.getGen(),
         .resource = name,
         .caller_span = static_cast<std::int64_t>(operator_span),
         .first_span = first,
         .span_count = count,
         .depth = depth});
    return result_->invocations.size() - 1;
  }

  void ExecuteXObject(const std::string& /*op*/, std::size_t operator_span) {
    const std::string name =
        NameOperand(operator_span, "invalid XObject operand");
    if (name.empty()) return;
    const QPDFObjectHandle xobject = Lookup("/XObject", name);
    if (!xobject.isStream()) {
      Block("MISSING_RESOURCE", operator_span, "missing XObject resource");
      return;
    }
    const QPDFObjectHandle dictionary = xobject.getDict();
    const QPDFObjectHandle subtype = dictionary.getKey("/Subtype");
    if (subtype.isNameAndEquals("/Form")) {
      ExecuteForm(name, xobject, operator_span);
      return;
    }
    if (!subtype.isNameAndEquals("/Image")) {
      Block("UNSUPPORTED_FORM_CONTEXT", operator_span,
            "unsupported XObject subtype");
      return;
    }
    const QPDFObjectHandle mask = dictionary.getKey("/ImageMask");
    if (mask.isBool() && mask.getBoolValue()) {
      AddPaint("stencil_mask", true, false, FirstSpan(operator_span),
               operator_span, current_.geometry_known,
               UnitSquare(current_.ctm));
    } else if (glyph_mode_ == GlyphMode::kUncolored) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "image in an uncolored glyph");
    } else if (!protected_) {
      AddImage(xobject, name, operator_span);
    }
  }

  void AddImage(const QPDFObjectHandle& image, const std::string& name,
                std::size_t operator_span) {
    const QPDFObjectHandle dictionary = image.getDict();
    const QPDFObjGen id = image.getObjGen();
    if (id.getObj() <= 0) {
      Block("UNSUPPORTED_FORM_CONTEXT", operator_span,
            "image XObject is not indirect");
      return;
    }
    ++result_->images_skipped;
    const QPDFObjectHandle alpha_in_data = dictionary.getKey("/SMaskInData");
    const bool opaque =
        dictionary.getKey("/SMask").isNull() &&
        dictionary.getKey("/Mask").isNull() &&
        (alpha_in_data.isNull() ||
         (alpha_in_data.isNumber() && alpha_in_data.getNumericValue() == 0)) &&
        current_.fill_alpha >= 1.0 && !current_.soft_mask;
    const Box bbox = UnitSquare(current_.ctm);
    const bool has_bbox = current_.geometry_known && AllFinite(bbox);
    TrackGlyphBounds(has_bbox, bbox);
    result_->images.push_back(
        {.instruction = instruction_,
         .operator_span = operator_span,
         .invocation = invocation_,
         .object_number = id.getObj(),
         .generation = id.getGen(),
         .resource = name,
         .has_bbox = has_bbox,
         .bbox = has_bbox ? bbox : Box{},
         .ctm = has_bbox ? current_.ctm : kIdentity,
         .opaque = opaque,
         .canvas_cover_eligible = CanvasCoverEligible(),
         .transfer_function = current_.transfer_function});
    RecordCandidate(false, -1);
  }

  void ExecuteInlineImage(std::size_t operator_span) {
    const bool stencil = InlineStencil(
        operator_span, result_->invocations[invocation_].first_span +
                           result_->invocations[invocation_].span_count);
    // A stencil mask paints with the inherited fill color, so an uncolored
    // glyph may hold one, as it may hold an /ImageMask XObject.
    if (glyph_mode_ == GlyphMode::kUncolored && !stencil) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "image in an uncolored glyph");
      return;
    }
    if (protected_) return;
    ++result_->images_skipped;
    const Box bbox = UnitSquare(current_.ctm);
    const bool has_bbox = current_.geometry_known && AllFinite(bbox);
    if (!stencil) TrackGlyphBounds(has_bbox, bbox);
    if (stencil) {
      if (current_.fill.family == "Pattern") {
        Block("UNSUPPORTED_PATTERN", operator_span, "pattern inline stencil");
      } else {
        RecordPaint("stencil_mask", true, false, FirstSpan(operator_span),
                    operator_span, has_bbox, bbox);
      }
    }
    result_->images.push_back(
        {.instruction = instruction_,
         .operator_span = operator_span,
         .invocation = invocation_,
         .object_number = 0,
         .generation = 0,
         .resource = "",
         .has_bbox = has_bbox,
         .bbox = has_bbox ? bbox : Box{},
         .ctm = has_bbox ? current_.ctm : kIdentity,
         .opaque =
             !stencil && current_.fill_alpha >= 1.0 && !current_.soft_mask,
         .canvas_cover_eligible = CanvasCoverEligible(),
         .transfer_function = !stencil && current_.transfer_function});
    RecordCandidate(false, -1);
  }

  // Executes a Form with the current state; its implicit q/Q leaves the
  // caller's state unchanged.
  void ExecuteForm(const std::string& name, const QPDFObjectHandle& form,
                   std::size_t operator_span) {
    if (kind_ == ContentKind::kGlyph) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "Form inside a Type 3 glyph");
      return;
    }
    const QPDFObjGen id = form.getObjGen();
    if (std::ranges::find(context_->active_forms, id) !=
        context_->active_forms.end()) {
      BlockStructuralCycle(operator_span, "recursive Form invocation");
      return;
    }
    const QPDFObjectHandle dictionary = form.getDict();
    if (!IsSupportedGroupSpace(dictionary.getKey("/Group"))) {
      Block("UNSUPPORTED_COLOR_SPACE", operator_span,
            "transparency group color space");
    }
    RunForm("form", name, form, operator_span, FormState(dictionary),
            protected_);
  }

  // The caller's state with the Form matrix, /BBox clip, and optional and
  // group membership applied.
  [[nodiscard]] GraphicsState FormState(
      const QPDFObjectHandle& dictionary) const {
    GraphicsState state = current_;
    Matrix matrix{};
    Box bbox{};
    const bool has_matrix = ReadMatrix(dictionary.getKey("/Matrix"), &matrix);
    const bool has_bbox = ReadBox(dictionary.getKey("/BBox"), &bbox);
    state.ctm = Compose(matrix, current_.ctm);
    state.geometry_known = current_.geometry_known && has_matrix && has_bbox &&
                           AllFinite(state.ctm);
    if (state.geometry_known) {
      state.clips.push_back({.matrix = state.ctm, .box = bbox});
      bool has_box = false;
      Box bounds{};
      for (const auto& [x, y] :
           {std::pair{bbox[0], bbox[1]}, std::pair{bbox[2], bbox[1]},
            std::pair{bbox[0], bbox[3]}, std::pair{bbox[2], bbox[3]}}) {
        Extend(state.ctm, x, y, &has_box, &bounds);
      }
      if (AllFinite(bounds)) NarrowClip(&state, bounds);
    } else {
      state.ctm = current_.ctm;
    }
    state.optional = Optional() || !dictionary.getKey("/OC").isNull();
    state.grouped =
        current_.grouped || dictionary.getKey("/Group").isDictionary();
    state.subtractive_group = SubtractiveGroup(dictionary.getKey("/Group"),
                                               current_.subtractive_group);
    return state;
  }

  void RunForm(const std::string& kind, const std::string& name,
               const QPDFObjectHandle& form, std::size_t operator_span,
               const GraphicsState& initial, bool protected_role) {
    QPDFObjectHandle resources = form.getDict().getKey("/Resources");
    if (!resources.isDictionary()) resources = resources_;
    const std::size_t invocation =
        BeginInvocation(kind, form, name, operator_span);
    context_->active_forms.push_back(form.getObjGen());
    ContentInterpreter(context_, resources, invocation, ContentKind::kForm,
                       initial, protected_role)
        .Run();
    context_->active_forms.pop_back();
  }

  // Runs a soft-mask group once per page in the protected role, so that the
  // streams it reaches keep their original bytes.
  void RunSoftMask(const QPDFObjectHandle& state, std::size_t operator_span) {
    const QPDFObjectHandle mask = state.getKey("/SMask");
    if (!mask.isDictionary()) return;
    const QPDFObjectHandle group = mask.getKey("/G");
    if (!group.isStream()) {
      Block("INVALID_CONTENT", operator_span, "soft mask has no group");
      return;
    }
    if (kind_ == ContentKind::kGlyph) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span,
            "soft mask inside a Type 3 glyph");
      return;
    }
    const QPDFObjGen id = group.getObjGen();
    if (std::ranges::find(context_->active_forms, id) !=
        context_->active_forms.end()) {
      BlockStructuralCycle(operator_span, "recursive soft-mask invocation");
      return;
    }
    if (!context_->soft_masks.insert({id, invocation_}).second) {
      return;
    }
    RunForm("soft_mask", "", group, operator_span, GraphicsState{}, true);
  }

  void ExecuteGraphicsState(const std::string& /*op*/,
                            std::size_t operator_span) {
    ++result_->graphics_state_uses;
    const std::string name =
        NameOperand(operator_span, "invalid ExtGState operand");
    if (name.empty()) return;
    const QPDFObjectHandle state = Lookup("/ExtGState", name);
    if (!state.isDictionary()) {
      Block("MISSING_RESOURCE", operator_span, "missing ExtGState resource");
      return;
    }
    RecordBlend(name, state, operator_span);
    ApplyTransparency(state);
    for (const auto& [key, minimum, target] :
         {std::tuple{"/LW", 0.0, &GraphicsState::line_width},
          std::tuple{"/ML", 1.0, &GraphicsState::miter_limit}}) {
      if (!state.hasKey(key)) continue;
      const QPDFObjectHandle value = state.getKey(key);
      if (!value.isNumber() || !std::isfinite(value.getNumericValue()) ||
          value.getNumericValue() < minimum) {
        current_.stroke_geometry_known = false;
      } else {
        current_.*target = value.getNumericValue();
      }
    }
    const QPDFObjectHandle intent = state.getKey("/RI");
    if (intent.isName()) current_.intent = IntentName(intent.getName());
    ApplyOverprint(state);
    ApplyTransferFunction(state);
    RunSoftMask(state, operator_span);
    if (state.hasKey("/Font")) {
      const QPDFObjectHandle font = state.getKey("/Font");
      if (!font.isArray() || font.getArrayNItems() != 2 ||
          !font.getArrayItem(0).isDictionary() ||
          !font.getArrayItem(1).isNumber()) {
        Block("INVALID_CONTENT", operator_span, "invalid ExtGState font");
        return;
      }
      SelectFont(font.getArrayItem(0));
      current_.font_size = font.getArrayItem(1).getNumericValue();
    }
  }

  // Tracks constant fill alpha and the soft mask; an unreadable alpha counts
  // as transparent.
  void ApplyTransparency(const QPDFObjectHandle& state) {
    if (state.hasKey("/ca")) {
      const QPDFObjectHandle alpha = state.getKey("/ca");
      current_.fill_alpha = alpha.isNumber() ? alpha.getNumericValue() : 0.0;
    }
    if (state.hasKey("/SMask")) {
      current_.soft_mask = !state.getKey("/SMask").isNameAndEquals("/None");
    }
  }

  // /OP sets stroke overprint, and fill overprint unless /op is present.
  void ApplyOverprint(const QPDFObjectHandle& state) {
    const QPDFObjectHandle stroke = state.getKey("/OP");
    const QPDFObjectHandle fill = state.getKey("/op");
    if (stroke.isBool()) {
      current_.stroke_overprint = stroke.getBoolValue();
      if (!fill.isBool()) current_.fill_overprint = stroke.getBoolValue();
    }
    if (fill.isBool()) current_.fill_overprint = fill.getBoolValue();
  }

  void ApplyTransferFunction(const QPDFObjectHandle& state) {
    const bool newer = state.hasKey("/TR2");
    const QPDFObjectHandle function = state.getKey(newer ? "/TR2" : "/TR");
    if (function.isNull()) return;
    current_.transfer_function =
        !function.isNameAndEquals("/Identity") &&
        !(newer && function.isNameAndEquals("/Default"));
  }

  static bool IsNormalBlendName(const QPDFObjectHandle& name) {
    return name.isNameAndEquals("/Normal") ||
           name.isNameAndEquals("/Compatible");
  }

  // Blend modes whose result under color inversion equals another standard
  // mode (or the same one) applied to the inverted colors. Difference,
  // SoftLight, and Exclusion have no such dual.
  static bool HasInversionDual(const QPDFObjectHandle& name) {
    static constexpr std::array<std::string_view, 13> kModes = {
        "/Normal",  "/Compatible", "/Multiply",  "/Screen",  "/Darken",
        "/Lighten", "/ColorDodge", "/ColorBurn", "/Overlay", "/HardLight",
        "/Hue",     "/Saturation", "/Color"};
    if (!name.isName()) return false;
    const std::string mode = name.getName();
    return mode == "/Luminosity" ||
           std::ranges::find(kModes, mode) != kModes.end();
  }

  // Records an ExtGState that selects a non-normal blend mode. A viewer picks
  // the first mode it supports from an array, so every entry needs a dual.
  void RecordBlend(const std::string& resource, const QPDFObjectHandle& state,
                   std::size_t operator_span) {
    const QPDFObjectHandle mode = state.getKey("/BM");
    if (mode.isNull()) return;
    std::vector<QPDFObjectHandle> names;
    if (mode.isArray()) {
      names = mode.getArrayAsVector();
    } else {
      names.push_back(mode);
    }
    current_.blended = !std::ranges::all_of(names, IsNormalBlendName);
    if (names.empty() || !std::ranges::all_of(names, HasInversionDual)) {
      Block("UNSUPPORTED_BLEND_MODE", operator_span,
            "blend mode has no inversion dual");
      return;
    }
    if (std::ranges::all_of(names, IsNormalBlendName)) return;
    if (current_.subtractive_group) {
      Block("UNSUPPORTED_BLEND_MODE", operator_span,
            "non-normal blend mode in a subtractive group");
      return;
    }
    std::vector<std::string> modes;
    modes.reserve(names.size());
    for (const QPDFObjectHandle& name : names) modes.push_back(name.getName());
    const QPDFObjGen id = state.getObjGen();
    result_->blends.push_back({.instruction = instruction_,
                               .resource = resource,
                               .state_object = id.getObj(),
                               .state_generation = id.getGen(),
                               .modes = std::move(modes),
                               .operator_span = operator_span,
                               .invocation = invocation_,
                               .protected_role = protected_});
  }

  void RecordShading(const std::string& kind, const std::string& resource,
                     const QPDFObjectHandle& shading,
                     const QPDFObjectHandle& pattern,
                     std::size_t operator_span) {
    // An indirect shading pattern may hold its shading as a direct
    // dictionary; a revision of the pattern then replaces it.
    const bool nested = kind == "pattern" && shading.isDictionary();
    const bool direct = kind == "direct";
    if ((!shading.isDictionary() && !shading.isStream()) ||
        (shading.getObjGen().getObj() == 0 && !nested && !direct) ||
        (kind == "pattern" && pattern.getObjGen().getObj() == 0)) {
      Block("UNSUPPORTED_SHADING", operator_span,
            "shading needs indirect resources");
      return;
    }
    const QPDFObjectHandle dictionary =
        shading.isStream() ? shading.getDict() : shading;
    const QPDFObjectHandle type = dictionary.getKey("/ShadingType");
    if (!type.isInteger() || type.getIntValue() < 1 || type.getIntValue() > 7) {
      Block("UNSUPPORTED_SHADING", operator_span, "shading type");
      return;
    }
    const QPDFObjGen shading_id = shading.getObjGen();
    const QPDFObjGen pattern_id = pattern.getObjGen();
    result_->shadings.push_back(
        {.instruction = instruction_,
         .kind = kind,
         .resource = resource,
         .shading_object = shading_id.getObj(),
         .shading_generation = shading_id.getGen(),
         .pattern_object = pattern_id.getObj(),
         .pattern_generation = pattern_id.getGen(),
         .operator_span = operator_span,
         .invocation = invocation_,
         .intent = current_.intent,
         .overprint = current_.fill_overprint,
         .transparent = current_.fill_alpha < 1.0 || current_.soft_mask ||
                        current_.grouped,
         .transfer_function = current_.transfer_function,
         .protected_role = protected_,
         .has_bbox = direct && current_.clip_known,
         .bbox = direct && current_.clip_known ? current_.clip_box : Box{}});
    if (direct) TrackGlyphBounds(current_.clip_known, current_.clip_box);
    RecordCandidate(false, -1);
  }

  void ExecuteShading(const std::string& /*op*/, std::size_t operator_span) {
    if (operands_.size() != 1 || operands_[0].kind != "name") {
      Block("INVALID_CONTENT", operator_span, "invalid shading operands");
      return;
    }
    const std::string name = operands_[0].value;
    const QPDFObjectHandle shading = Lookup("/Shading", name);
    if (shading.isNull()) {
      Block("MISSING_RESOURCE", operator_span, "missing shading resource");
      return;
    }
    RecordShading("direct", name, shading, QPDFObjectHandle::newNull(),
                  operator_span);
  }

  void ExecuteUnsupported(const std::string& /*op*/,
                          std::size_t operator_span) {
    Block("UNSUPPORTED_INLINE_IMAGE", operator_span, "inline image");
  }

  void ExecuteCompatibility(const std::string& op, std::size_t operator_span) {
    if (op == "BX") {
      ++compatibility_depth_;
    } else if (compatibility_depth_ == 0) {
      Block("INVALID_CONTENT", operator_span, "EX without BX");
    } else {
      --compatibility_depth_;
    }
  }

  void ExecuteInvalid(const std::string& /*op*/, std::size_t operator_span) {
    Block("INVALID_CONTENT", operator_span, "operator invalid in page content");
  }

  PageContext* context_;
  PageInterpretation* result_;
  const InterpretLimits& limits_;
  QPDFObjectHandle resources_;
  std::size_t invocation_;
  ContentKind kind_;
  bool protected_;
  GraphicsState current_;
  std::vector<GraphicsState> stack_;
  std::vector<Operand> operands_;
  GlyphUse glyph_use_;
  GlyphMode glyph_mode_ = GlyphMode::kUnknown;
  std::size_t instruction_ = 0;
  std::size_t depth_ = 0;
  std::size_t composite_first_ = 0;
  std::size_t path_start_ = 0;
  std::size_t compatibility_depth_ = 0;
  bool in_path_ = false;
  bool in_text_ = false;
  Matrix text_matrix_ = kIdentity;
  bool text_geometry_known_ = true;
  // The current path's transformed bounds and shape.
  bool path_valid_ = false;
  bool path_has_box_ = false;
  Box path_box_{};
  Box path_rect_{};
  std::size_t path_rects_ = 0;
  std::size_t path_other_ops_ = 0;
  bool pending_clip_ = false;
  bool text_clip_ = false;
  std::vector<bool> marked_optional_;
};

// Returns the appearance streams of one /AP entry: the stream itself, or the
// streams of a state map in name order.
std::vector<std::pair<std::string, QPDFObjectHandle>> AppearanceStreams(
    const std::string& entry, const QPDFObjectHandle& value) {
  std::vector<std::pair<std::string, QPDFObjectHandle>> streams;
  if (value.isStream()) {
    streams.emplace_back(entry, value);
  } else if (value.isDictionary()) {
    for (const std::string& state : value.getKeys()) {
      const QPDFObjectHandle stream = value.getKey(state);
      std::string name = entry;
      name.append(" ").append(state);
      if (stream.isStream()) streams.emplace_back(std::move(name), stream);
    }
  }
  return streams;
}

// Runs one appearance stream as an invocation of the page, from the default
// state over its own resources only.
void RunAppearance(const QPDFObjectHandle& annotation, const std::string& name,
                   const QPDFObjectHandle& stream, PageContext* context) {
  PageInterpretation* result = context->result;
  const InterpretLimits& limits = *context->limits;
  if (result->invocations.size() >= limits.max_invocations) {
    throw std::runtime_error("RESOURCE_LIMIT: content invocations");
  }
  const std::string decoded =
      DecodeStream(stream, limits.max_decoded_bytes - context->decoded_bytes);
  context->decoded_bytes += decoded.size();
  const std::size_t first = result->spans.size();
  if (first >= limits.max_tokens) {
    throw std::runtime_error("RESOURCE_LIMIT: content tokens");
  }
  const QPDFObjGen id = stream.getObjGen();
  std::vector<LexicalSpan> spans =
      ScanForInterpretation(decoded,
                            {{.object_number = id.getObj(),
                              .generation = id.getGen(),
                              .start = 0,
                              .end = decoded.size()}},
                            limits.max_tokens - first);
  const std::size_t count = spans.size();
  result->spans.insert(result->spans.end(),
                       std::make_move_iterator(spans.begin()),
                       std::make_move_iterator(spans.end()));
  result->invocations.push_back({.kind = "appearance",
                                 .parent = 0,
                                 .object_number = id.getObj(),
                                 .generation = id.getGen(),
                                 .resource = name,
                                 .caller_span = -1,
                                 .first_span = first,
                                 .span_count = count,
                                 .depth = 1});
  const QPDFObjectHandle dictionary = stream.getDict();
  if (!IsSupportedGroupSpace(dictionary.getKey("/Group")) &&
      result->blocker_count++ < kMaxRecordedBlockers) {
    result->blockers.push_back(
        {.code = "UNSUPPORTED_COLOR_SPACE",
         .span = -1,
         .message = "appearance transparency group color space"});
  }
  QPDFObjectHandle resources = dictionary.getKey("/Resources");
  if (!resources.isDictionary()) resources = QPDFObjectHandle::newDictionary();
  context->active_forms.push_back(id);
  ContentInterpreter(
      context, resources, result->invocations.size() - 1, ContentKind::kForm,
      AppearanceState(annotation, dictionary, context->page_subtractive), false)
      .Run();
  context->active_forms.pop_back();
}

// Runs every annotation appearance of the page, in /Annots order and /N, /R,
// /D order.
void RunAppearances(const QPDFObjectHandle& page, PageContext* context) {
  const QPDFObjectHandle annotations = page.getKey("/Annots");
  if (!annotations.isArray()) return;
  context->annotations = true;
  for (const QPDFObjectHandle& annotation : annotations.getArrayAsVector()) {
    const QPDFObjectHandle appearance = annotation.getKeyIfDict("/AP");
    if (!appearance.isDictionary()) continue;
    for (const char* entry : {"/N", "/R", "/D"}) {
      for (const auto& [name, stream] :
           AppearanceStreams(entry, appearance.getKey(entry))) {
        RunAppearance(annotation, name, stream, context);
      }
    }
  }
}

void CheckLimits(const InterpretLimits& limits) {
  if (limits.max_decoded_bytes == 0 || limits.max_tokens == 0 ||
      limits.max_streams == 0 || limits.max_stack_depth == 0 ||
      limits.max_operands == 0 || limits.max_form_depth == 0 ||
      limits.max_invocations == 0) {
    throw std::invalid_argument("interpretation limits must be positive");
  }
}

}  // namespace

std::vector<PageInterpretation> InterpretPages(
    QPDF& pdf, const std::vector<std::size_t>& page_indexes,
    const InterpretLimits& limits) {
  CheckLimits(limits);
  const std::vector<QPDFObjectHandle>& pages = pdf.getAllPages();
  std::vector<PageInterpretation> results;
  results.reserve(page_indexes.size());
  for (const std::size_t page_index : page_indexes) {
    if (page_index >= pages.size()) {
      throw std::invalid_argument("page index is outside the document");
    }
    const QPDFObjectHandle& page = pages[page_index];
    const DecodedPage decoded =
        DecodePageContents(page, limits.max_decoded_bytes, limits.max_streams);
    PageInterpretation result{};
    result.page_index = page_index;
    result.spans = ScanForInterpretation(decoded.decoded, decoded.segments,
                                         limits.max_tokens);
    result.invocations.push_back({.kind = "page",
                                  .parent = -1,
                                  .object_number = 0,
                                  .generation = 0,
                                  .resource = "",
                                  .caller_span = -1,
                                  .first_span = 0,
                                  .span_count = result.spans.size(),
                                  .depth = 0});
    QPDFObjectHandle resources =
        QPDFPageObjectHelper(page).getAttribute("/Resources", false);
    if (!resources.isDictionary()) {
      resources = QPDFObjectHandle::newDictionary();
    }
    const bool page_subtractive =
        SubtractiveGroup(page.getKey("/Group"), false);
    PageContext context{.limits = &limits,
                        .result = &result,
                        .decoded_bytes = decoded.decoded.size(),
                        .page_subtractive = page_subtractive};
    GraphicsState initial;
    initial.subtractive_group = page_subtractive;
    ContentInterpreter(&context, resources, 0, ContentKind::kPage,
                       std::move(initial), false)
        .Run();
    RunAppearances(page, &context);
    results.push_back(std::move(result));
  }
  return results;
}

std::vector<PageInterpretation> InterpretPages(
    const std::string& path, const std::vector<std::size_t>& page_indexes,
    const InterpretLimits& limits) {
  CheckLimits(limits);
  QPDF pdf;
  pdf.setAttemptRecovery(false);
  pdf.processFile(path.c_str());
  return InterpretPages(pdf, page_indexes, limits);
}

}  // namespace nvert_native
