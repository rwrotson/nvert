// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/interpret.h"

#include <algorithm>
#include <cctype>
#include <cstddef>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#include <qpdf/QPDF.hh>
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
};

struct GraphicsState {
  ColorState fill;
  ColorState stroke;
  int render_mode = 0;
  bool type3_font = false;
};

// The family of a color space and the blocker it raises, if any.
struct SpaceInfo {
  std::string family;
  std::size_t components;
  std::string code;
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
    return {.family = "DeviceCMYK",
            .components = 4,
            .code = "MISSING_SOURCE_PROFILE"};
  }
  if (name == "/Pattern") {
    return {
        .family = "Pattern", .components = 0, .code = "UNSUPPORTED_PATTERN"};
  }
  return {.family = "", .components = 0, .code = ""};
}

// Returns the device space that a g, rg, or k operator selects.
SpaceInfo DeviceOperatorSpace(const std::string& lower_op) {
  if (lower_op == "g") return DeviceSpace("/DeviceGray");
  if (lower_op == "rg") return DeviceSpace("/DeviceRGB");
  return DeviceSpace("/DeviceCMYK");
}

SpaceInfo UnsupportedSpace(const std::string& family) {
  return {.family = family, .components = 0, .code = "UNSUPPORTED_COLOR_SPACE"};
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

// Interprets the instructions of one page in content order.
class PageInterpreter {
 public:
  PageInterpreter(QPDFObjectHandle resources, const InterpretLimits& limits,
                  PageInterpretation* result)
      : resources_(std::move(resources)), limits_(limits), result_(result) {}

  void Run() {
    CheckDefaultSpaces();
    const std::vector<LexicalSpan>& spans = result_->spans;
    for (std::size_t index = 0; index < spans.size(); ++index) {
      const LexicalSpan& span = spans[index];
      if (span.kind == "space" || span.kind == "comment") continue;
      if (!ReadToken(index, span)) return;
    }
    if (!operands_.empty() || depth_ != 0) {
      AddBlocker("INVALID_CONTENT", kInitial,
                 "content ends with unused operands");
    }
  }

 private:
  using Handler = void (PageInterpreter::*)(const std::string&, std::size_t);

  static const std::unordered_map<std::string, Handler>& Handlers() {
    static const auto* const kHandlers =
        new std::unordered_map<std::string, Handler>{
            {"m", &PageInterpreter::ExecutePathConstruction},
            {"l", &PageInterpreter::ExecutePathConstruction},
            {"c", &PageInterpreter::ExecutePathConstruction},
            {"v", &PageInterpreter::ExecutePathConstruction},
            {"y", &PageInterpreter::ExecutePathConstruction},
            {"h", &PageInterpreter::ExecutePathConstruction},
            {"re", &PageInterpreter::ExecutePathConstruction},
            {"S", &PageInterpreter::ExecutePaint},
            {"s", &PageInterpreter::ExecutePaint},
            {"f", &PageInterpreter::ExecutePaint},
            {"F", &PageInterpreter::ExecutePaint},
            {"f*", &PageInterpreter::ExecutePaint},
            {"B", &PageInterpreter::ExecutePaint},
            {"B*", &PageInterpreter::ExecutePaint},
            {"b", &PageInterpreter::ExecutePaint},
            {"b*", &PageInterpreter::ExecutePaint},
            {"n", &PageInterpreter::ExecutePaint},
            {"g", &PageInterpreter::ExecuteDeviceColor},
            {"G", &PageInterpreter::ExecuteDeviceColor},
            {"rg", &PageInterpreter::ExecuteDeviceColor},
            {"RG", &PageInterpreter::ExecuteDeviceColor},
            {"k", &PageInterpreter::ExecuteDeviceColor},
            {"K", &PageInterpreter::ExecuteDeviceColor},
            {"cs", &PageInterpreter::ExecuteColorSpace},
            {"CS", &PageInterpreter::ExecuteColorSpace},
            {"sc", &PageInterpreter::ExecuteColorComponents},
            {"SC", &PageInterpreter::ExecuteColorComponents},
            {"scn", &PageInterpreter::ExecuteColorComponents},
            {"SCN", &PageInterpreter::ExecuteColorComponents},
            {"q", &PageInterpreter::ExecuteSave},
            {"Q", &PageInterpreter::ExecuteRestore},
            {"BT", &PageInterpreter::ExecuteTextObject},
            {"ET", &PageInterpreter::ExecuteTextObject},
            {"Tf", &PageInterpreter::ExecuteFont},
            {"Tr", &PageInterpreter::ExecuteRenderMode},
            {"Tj", &PageInterpreter::ExecuteShowText},
            {"TJ", &PageInterpreter::ExecuteShowText},
            {"'", &PageInterpreter::ExecuteShowText},
            {"\"", &PageInterpreter::ExecuteShowText},
            {"Do", &PageInterpreter::ExecuteXObject},
            {"gs", &PageInterpreter::ExecuteGraphicsState},
            {"sh", &PageInterpreter::ExecuteUnsupported},
            {"BI", &PageInterpreter::ExecuteUnsupported},
            {"BX", &PageInterpreter::ExecuteCompatibility},
            {"EX", &PageInterpreter::ExecuteCompatibility},
            {"d0", &PageInterpreter::ExecuteInvalid},
            {"d1", &PageInterpreter::ExecuteInvalid},
            {"ID", &PageInterpreter::ExecuteInvalid},
            {"EI", &PageInterpreter::ExecuteInvalid},
            {"w", &PageInterpreter::ExecuteStateOnly},
            {"J", &PageInterpreter::ExecuteStateOnly},
            {"j", &PageInterpreter::ExecuteStateOnly},
            {"M", &PageInterpreter::ExecuteStateOnly},
            {"d", &PageInterpreter::ExecuteStateOnly},
            {"ri", &PageInterpreter::ExecuteStateOnly},
            {"i", &PageInterpreter::ExecuteStateOnly},
            {"cm", &PageInterpreter::ExecuteStateOnly},
            {"Tc", &PageInterpreter::ExecuteStateOnly},
            {"Tw", &PageInterpreter::ExecuteStateOnly},
            {"Tz", &PageInterpreter::ExecuteStateOnly},
            {"TL", &PageInterpreter::ExecuteStateOnly},
            {"Ts", &PageInterpreter::ExecuteStateOnly},
            {"Td", &PageInterpreter::ExecuteStateOnly},
            {"TD", &PageInterpreter::ExecuteStateOnly},
            {"Tm", &PageInterpreter::ExecuteStateOnly},
            {"T*", &PageInterpreter::ExecuteStateOnly},
            {"W", &PageInterpreter::ExecuteStateOnly},
            {"W*", &PageInterpreter::ExecuteStateOnly},
            {"MP", &PageInterpreter::ExecuteStateOnly},
            {"DP", &PageInterpreter::ExecuteStateOnly},
            {"BMC", &PageInterpreter::ExecuteStateOnly},
            {"BDC", &PageInterpreter::ExecuteStateOnly},
            {"EMC", &PageInterpreter::ExecuteStateOnly},
    };
    return *kHandlers;
  }

  // Returns false when interpretation cannot continue past this token.
  bool ReadToken(std::size_t index, const LexicalSpan& span) {
    if (span.kind == "array_open" || span.kind == "dict_open") {
      if (depth_ == 0) composite_first_ = index;
      if (++depth_ > limits_.max_stack_depth) {
        throw std::runtime_error("RESOURCE_LIMIT: content operand nesting");
      }
      return true;
    }
    if (span.kind == "array_close" || span.kind == "dict_close") {
      return CloseComposite(index, span.kind);
    }
    if (span.kind == "brace_open" || span.kind == "brace_close") {
      Block("INVALID_CONTENT", index, "braces are not valid page content");
      return false;
    }
    if (depth_ > 0) {
      if (span.kind == "word") {
        Block("INVALID_CONTENT", index,
              "operator inside an operand array or dictionary");
        return false;
      }
      return true;
    }
    if (span.kind != "word") {
      PushOperand(
          {.kind = span.kind,
           .first_span = index,
           .value = span.kind == "name" ? NormalizeName(span.raw) : span.raw});
      return true;
    }
    Execute(span.raw, index);
    operands_.clear();
    ++instruction_;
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
                  const std::string& message) {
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

  void CheckDefaultSpaces() {
    const QPDFObjectHandle spaces = resources_.getKeyIfDict("/ColorSpace");
    if (!spaces.isDictionary()) return;
    for (const char* key : {"/DefaultGray", "/DefaultRGB", "/DefaultCMYK"}) {
      if (spaces.hasKey(key)) {
        AddBlocker("UNSUPPORTED_COLOR_SPACE", kInitial,
                   "default color space remaps device colors");
      }
    }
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
    device = DeviceSpace(family);
    if (!device.family.empty() &&
        (value.getArrayNItems() == 1 || device.family == "Pattern")) {
      return device;
    }
    return UnsupportedSpace(family.substr(1));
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
    std::vector<std::size_t> operand_spans;
    operand_spans.reserve(operands_.size());
    for (const Operand& operand : operands_) {
      operand_spans.push_back(operand.first_span);
    }
    result_->color_ops.push_back({.instruction = instruction_,
                                  .target = target,
                                  .op = op,
                                  .family = state.family,
                                  .resource = resource,
                                  .operand_spans = std::move(operand_spans),
                                  .first_span = FirstSpan(operator_span),
                                  .operator_span = operator_span,
                                  .space_source = state.space_source});
  }

  void AddPaint(const std::string& kind, bool uses_fill, bool uses_stroke,
                std::size_t start_span, std::size_t operator_span) {
    result_->paints.push_back(
        {.instruction = instruction_,
         .kind = kind,
         .render_mode = kind == "text" ? current_.render_mode : -1,
         .uses_fill = uses_fill,
         .uses_stroke = uses_stroke,
         .fill_source = current_.fill.color_source,
         .stroke_source = current_.stroke.color_source,
         .start_span = start_span,
         .operator_span = operator_span});
  }

  void Execute(const std::string& op, std::size_t operator_span) {
    const auto& handlers = Handlers();
    const auto handler = handlers.find(op);
    if (handler != handlers.end()) {
      (this->*(handler->second))(op, operator_span);
    } else if (compatibility_depth_ == 0) {
      Block("UNSUPPORTED_OPERATOR", operator_span, "unknown operator");
    }
  }

  void ExecuteStateOnly(const std::string& /*op*/,
                        std::size_t /*operator_span*/) {}

  void ExecutePathConstruction(const std::string& /*op*/,
                               std::size_t operator_span) {
    if (!in_path_) {
      in_path_ = true;
      path_start_ = FirstSpan(operator_span);
    }
  }

  void ExecutePaint(const std::string& op, std::size_t operator_span) {
    const std::size_t start = in_path_ ? path_start_ : FirstSpan(operator_span);
    in_path_ = false;
    if (op == "n") return;
    const bool fill = op != "S" && op != "s";
    const bool stroke = op != "f" && op != "F" && op != "f*";
    std::string kind = "path_fill_stroke";
    if (!stroke) {
      kind = "path_fill";
    } else if (!fill) {
      kind = "path_stroke";
    }
    AddPaint(kind, fill, stroke, start, operator_span);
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

  void BlockColorInPath(std::size_t operator_span) {
    if (in_path_) {
      Block("INVALID_CONTENT", operator_span,
            "color operator inside a path object");
    }
  }

  // Applies g, rg, k, and their stroking forms.
  void ExecuteDeviceColor(const std::string& op, std::size_t operator_span) {
    BlockColorInPath(operator_span);
    const SpaceInfo space = DeviceOperatorSpace(Lowercase(op));
    if (!HasNumbers(space.components)) {
      Block("INVALID_CONTENT", operator_span, "invalid color operands");
      return;
    }
    if (!space.code.empty()) {
      Block(space.code, operator_span, "DeviceCMYK requires a source profile");
    }
    const std::int64_t index = NextColorOpIndex();
    ColorState& state = TargetState(op);
    state = {.family = space.family,
             .components = space.components,
             .supported = space.code.empty(),
             .space_source = index,
             .color_source = index};
    AddColorOp(TargetName(op), op, state, "", operator_span);
  }

  // Applies cs and CS, which also reset the color to the space's initial one.
  void ExecuteColorSpace(const std::string& op, std::size_t operator_span) {
    BlockColorInPath(operator_span);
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
             .color_source = index};
    AddColorOp(TargetName(op), op, state, name, operator_span);
  }

  // Applies sc, scn, SC, and SCN in the current color space.
  void ExecuteColorComponents(const std::string& op,
                              std::size_t operator_span) {
    BlockColorInPath(operator_span);
    if (!operands_.empty() && operands_.back().kind == "name") {
      Block("UNSUPPORTED_PATTERN", operator_span, "pattern color");
      return;
    }
    ColorState& state = TargetState(op);
    if (state.supported && !HasNumbers(state.components)) {
      Block("INVALID_CONTENT", operator_span, "invalid color operands");
      return;
    }
    state.color_source = NextColorOpIndex();
    AddColorOp(TargetName(op), op, state, "", operator_span);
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
  }

  void ExecuteFont(const std::string& /*op*/, std::size_t operator_span) {
    if (operands_.size() != 2 || operands_[0].kind != "name" ||
        !IsNumber(operands_[1])) {
      Block("INVALID_CONTENT", operator_span, "invalid font operands");
      return;
    }
    const QPDFObjectHandle font = Lookup("/Font", operands_[0].value);
    if (!font.isDictionary()) {
      Block("MISSING_RESOURCE", operator_span, "missing font resource");
      current_.type3_font = false;
      return;
    }
    current_.type3_font = font.getKey("/Subtype").isNameAndEquals("/Type3");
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

  void ExecuteShowText(const std::string& /*op*/, std::size_t operator_span) {
    if (!in_text_) {
      Block("INVALID_CONTENT", operator_span, "text shown outside BT/ET");
    }
    if (current_.type3_font) {
      Block("UNSUPPORTED_TYPE3_FONT", operator_span, "Type 3 font text");
      return;
    }
    const int mode = current_.render_mode;
    const bool fill = mode == 0 || mode == 2 || mode == 4 || mode == 6;
    const bool stroke = mode == 1 || mode == 2 || mode == 5 || mode == 6;
    if (fill || stroke) {
      AddPaint("text", fill, stroke, FirstSpan(operator_span), operator_span);
    }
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
    if (!subtype.isNameAndEquals("/Image")) {
      Block("UNSUPPORTED_FORM_CONTEXT", operator_span,
            subtype.isNameAndEquals("/Form") ? "Form XObject invocation"
                                             : "unsupported XObject subtype");
      return;
    }
    const QPDFObjectHandle mask = dictionary.getKey("/ImageMask");
    if (mask.isBool() && mask.getBoolValue()) {
      AddPaint("stencil_mask", true, false, FirstSpan(operator_span),
               operator_span);
    } else {
      ++result_->images_skipped;
    }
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
    if (!IsNormalBlendMode(state.getKey("/BM"))) {
      Block("UNSUPPORTED_BLEND_MODE", operator_span,
            "non-normal blend mode is not qualified");
    }
    if (state.hasKey("/Font")) {
      const QPDFObjectHandle font = state.getKey("/Font");
      if (!font.isArray() || font.getArrayNItems() != 2 ||
          !font.getArrayItem(0).isDictionary() ||
          !font.getArrayItem(1).isNumber()) {
        Block("INVALID_CONTENT", operator_span, "invalid ExtGState font");
        return;
      }
      current_.type3_font =
          font.getArrayItem(0).getKey("/Subtype").isNameAndEquals("/Type3");
    }
  }

  static bool IsNormalBlendName(const QPDFObjectHandle& name) {
    return name.isNameAndEquals("/Normal") ||
           name.isNameAndEquals("/Compatible");
  }

  // Normal and Compatible compose affinely; a viewer picks the first blend mode
  // it supports from an array, so every entry must be one of them.
  static bool IsNormalBlendMode(const QPDFObjectHandle& mode) {
    if (mode.isNull()) return true;
    if (mode.isName()) return IsNormalBlendName(mode);
    if (!mode.isArray() || mode.getArrayNItems() == 0) return false;
    return std::ranges::all_of(mode.getArrayAsVector(), IsNormalBlendName);
  }

  void ExecuteUnsupported(const std::string& op, std::size_t operator_span) {
    if (op == "sh") {
      Block("UNSUPPORTED_SHADING", operator_span, "shading operator");
    } else {
      Block("UNSUPPORTED_INLINE_IMAGE", operator_span, "inline image");
    }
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

  QPDFObjectHandle resources_;
  const InterpretLimits& limits_;
  PageInterpretation* result_;
  GraphicsState current_;
  std::vector<GraphicsState> stack_;
  std::vector<Operand> operands_;
  std::size_t instruction_ = 0;
  std::size_t depth_ = 0;
  std::size_t composite_first_ = 0;
  std::size_t path_start_ = 0;
  std::size_t compatibility_depth_ = 0;
  bool in_path_ = false;
  bool in_text_ = false;
};

void CheckLimits(const InterpretLimits& limits) {
  if (limits.max_decoded_bytes == 0 || limits.max_tokens == 0 ||
      limits.max_streams == 0 || limits.max_stack_depth == 0 ||
      limits.max_operands == 0) {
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
    bool stopped = false;
    result.spans = ScanDecoded(decoded.decoded, decoded.segments,
                               limits.max_tokens, &stopped);
    QPDFObjectHandle resources =
        QPDFPageObjectHelper(page).getAttribute("/Resources", false);
    if (!resources.isDictionary()) {
      resources = QPDFObjectHandle::newDictionary();
    }
    PageInterpreter(resources, limits, &result).Run();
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
