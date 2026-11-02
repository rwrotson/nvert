// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/scan.h"

#include <zconf.h>
#include <zlib.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <exception>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <vector>

#include <qpdf/BufferInputSource.hh>
#include <qpdf/Constants.h>
#include <qpdf/Pipeline.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFTokenizer.hh>
#include <qpdf/Types.h>

namespace nvert_native {
namespace {

constexpr std::size_t kMaxInlineFilterChain = 8;

// Collects decoded stream bytes and rejects output beyond a byte limit.
class LimitedBuffer final : public Pipeline {
 public:
  explicit LimitedBuffer(std::size_t limit)
      : Pipeline("nvert bounded decoded stream", nullptr), limit_(limit) {}

  void write(const unsigned char* data, std::size_t length) override {
    if (length > limit_ - content_.size()) {
      limit_exceeded_ = true;
      throw std::runtime_error("RESOURCE_LIMIT: decoded stream bytes");
    }
    content_.append(reinterpret_cast<const char*>(data), length);
  }

  void finish() override {}

  [[nodiscard]] const std::string& Content() const { return content_; }
  [[nodiscard]] bool LimitExceeded() const { return limit_exceeded_; }

 private:
  std::size_t limit_;
  std::string content_;
  bool limit_exceeded_ = false;
};

std::string TokenKind(QPDFTokenizer::token_type_e type) {
  switch (type) {
    case QPDFTokenizer::tt_array_close:
      return "array_close";
    case QPDFTokenizer::tt_array_open:
      return "array_open";
    case QPDFTokenizer::tt_brace_close:
      return "brace_close";
    case QPDFTokenizer::tt_brace_open:
      return "brace_open";
    case QPDFTokenizer::tt_dict_close:
      return "dict_close";
    case QPDFTokenizer::tt_dict_open:
      return "dict_open";
    case QPDFTokenizer::tt_integer:
      return "integer";
    case QPDFTokenizer::tt_name:
      return "name";
    case QPDFTokenizer::tt_real:
      return "real";
    case QPDFTokenizer::tt_string:
      return "string";
    case QPDFTokenizer::tt_null:
      return "null";
    case QPDFTokenizer::tt_bool:
      return "bool";
    case QPDFTokenizer::tt_word:
      return "word";
    case QPDFTokenizer::tt_space:
      return "space";
    case QPDFTokenizer::tt_comment:
      return "comment";
    // The scanner handles bad tokens and EOF before naming a token.
    case QPDFTokenizer::tt_bad:
    case QPDFTokenizer::tt_eof:
    case QPDFTokenizer::tt_inline_image:
      break;
  }
  throw std::runtime_error("MALFORMED_INPUT: unexpected token type");
}

bool IsWhite(char value) {
  return value == '\0' || value == '\t' || value == '\n' || value == '\f' ||
         value == '\r' || value == ' ';
}

std::size_t PositiveInteger(const std::string& value) {
  std::size_t result = 0;
  const auto [end, error] =
      std::from_chars(value.data(), value.data() + value.size(), result);
  if (error != std::errc() || end != value.data() + value.size() ||
      result == 0) {
    throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image dimension");
  }
  return result;
}

class Inflater {
 public:
  Inflater() {
    if (inflateInit(&state_) != Z_OK) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Flate decoder");
    }
  }
  ~Inflater() { inflateEnd(&state_); }
  Inflater(const Inflater&) = delete;
  Inflater& operator=(const Inflater&) = delete;

  [[nodiscard]] z_stream& State() { return state_; }

 private:
  z_stream state_{};
};

std::size_t FlateLength(const std::string& content, std::size_t start) {
  Inflater inflater;
  z_stream& decoder = inflater.State();
  constexpr std::size_t kMaxSamples = std::size_t{4} * 1024 * 1024;
  constexpr std::size_t kBufferSize = 4096;
  std::array<unsigned char, kBufferSize> output{};
  std::size_t input_end = start;
  while (true) {
    if (decoder.avail_in == 0 && input_end < content.size()) {
      const std::size_t count =
          std::min(content.size() - input_end,
                   static_cast<std::size_t>(std::numeric_limits<uInt>::max()));
      decoder.next_in = reinterpret_cast<Bytef*>(
          const_cast<char*>(content.data() + input_end));
      decoder.avail_in = static_cast<uInt>(count);
      input_end += count;
    }
    decoder.next_out = output.data();
    decoder.avail_out = static_cast<uInt>(output.size());
    const int status = inflate(&decoder, Z_NO_FLUSH);
    const std::size_t consumed = input_end - decoder.avail_in - start;
    const bool oversized = decoder.total_out > kMaxSamples;
    const bool complete = status == Z_STREAM_END;
    if (oversized) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Flate sample limit");
    }
    if (complete) return consumed;
    if (status != Z_OK) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: invalid Flate data");
    }
  }
}

std::size_t LzwLength(const std::string& content, std::size_t start) {
  constexpr std::size_t kMaxEncodedBytes = std::size_t{8} * 1024 * 1024;
  constexpr std::size_t kMaxClearCodes = 1024;
  const std::size_t available =
      std::min(content.size() - start, kMaxEncodedBytes);
  std::size_t bits = 0;
  std::size_t clear_codes = 0;
  std::size_t next_code = 258;
  std::size_t width = 9;
  bool previous = false;
  bool saw_clear = false;
  while (bits + width <= available * 8) {
    const std::size_t byte = bits / 8;
    std::uint32_t window = 0;
    for (std::size_t index = 0; index < 3; ++index) {
      window = (window << 8) |
               (byte + index < available
                    ? static_cast<unsigned char>(content[start + byte + index])
                    : 0);
    }
    const std::uint32_t code =
        (window >> (24 - (bits % 8) - width)) & ((1U << width) - 1);
    bits += width;
    if (code == 256) {
      if (++clear_codes > kMaxClearCodes) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: LZW clear limit");
      }
      next_code = 258;
      width = 9;
      previous = false;
      saw_clear = true;
      continue;
    }
    if (!saw_clear) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: LZW clear code");
    }
    if (code == 257) {
      const std::size_t length = (bits + 7) / 8;
      const std::size_t padding = (length * 8) - bits;
      if ((static_cast<unsigned char>(content[start + length - 1]) &
           ((1U << padding) - 1)) != 0) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: LZW padding");
      }
      return length;
    }
    if (previous && next_code <= 4095) {
      ++next_code;
      if (width < 12 && next_code == (1U << width) - 1) ++width;
    }
    previous = true;
  }
  throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: LZW end code");
}

struct JpegMarker {
  int code;
  std::size_t position;
};

bool IsJpegRestart(int marker) { return marker >= 0xd0 && marker <= 0xd7; }

JpegMarker NextJpegMarker(const std::string& content, std::size_t position,
                          std::size_t end, bool in_scan) {
  while (position < end) {
    if (static_cast<unsigned char>(content[position++]) != 0xff) {
      if (in_scan) continue;
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG marker");
    }
    while (position < end &&
           static_cast<unsigned char>(content[position]) == 0xff) {
      ++position;
    }
    if (position >= end) return {.code = -1, .position = position};
    const auto marker = static_cast<unsigned char>(content[position++]);
    if (in_scan && (marker == 0x00 || IsJpegRestart(marker))) {
      continue;
    }
    return {.code = marker, .position = position};
  }
  return {.code = -1, .position = position};
}

std::size_t JpegSegmentEnd(const std::string& content, std::size_t position,
                           std::size_t end) {
  if (end - position < 2) {
    throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG segment length");
  }
  const std::size_t segment_length =
      (static_cast<unsigned char>(content[position]) << 8) |
      static_cast<unsigned char>(content[position + 1]);
  if (segment_length < 2 || segment_length > end - position) {
    throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG segment length");
  }
  return position + segment_length;
}

std::size_t JpegLength(const std::string& content, std::size_t start) {
  constexpr std::size_t kMaxEncodedBytes = std::size_t{8} * 1024 * 1024;
  const std::size_t end =
      start + std::min(content.size() - start, kMaxEncodedBytes);
  if (end - start < 2 || static_cast<unsigned char>(content[start]) != 0xff ||
      static_cast<unsigned char>(content[start + 1]) != 0xd8) {
    throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG start marker");
  }
  std::size_t position = start + 2;
  bool in_scan = false;
  bool saw_scan = false;
  while (position < end) {
    const JpegMarker marker = NextJpegMarker(content, position, end, in_scan);
    position = marker.position;
    if (marker.code < 0) break;
    if (marker.code == 0xd9 && saw_scan) return position - start;
    if (marker.code == 0x00 || marker.code == 0xd8 || marker.code == 0xd9 ||
        IsJpegRestart(marker.code) || marker.code == 0x01) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG marker");
    }
    position = JpegSegmentEnd(content, position, end);
    in_scan = marker.code == 0xda;
    saw_scan = saw_scan || in_scan;
  }
  throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: JPEG end marker");
}

// The component count of a device color space name or abbreviation, or 0.
int DeviceChannels(std::string_view value) {
  for (const InlineName& entry : kInlineColorSpaces) {
    if (value == entry.abbreviation || value == entry.name) {
      return entry.channels;
    }
  }
  return 0;
}

struct InlineHeader {
  enum class Filter : std::uint8_t {
    kNone,
    kAsciiHex,
    kAscii85,
    kRunLength,
    kFlate,
    kLzw,
    kDct,
  };

  std::size_t width = 0;
  std::size_t height = 0;
  std::size_t channels = 0;
  std::size_t bits = 0;
  bool bits_seen = false;
  bool named_space = false;
  bool interpolate_seen = false;
  bool image_mask_seen = false;
  bool stencil = false;
  bool indexed_space = false;
  std::size_t indexed_base_channels = 0;
  std::size_t indexed_entries = 0;
  bool decode_seen = false;
  std::size_t decode_values = 0;
  bool params_seen = false;
  bool params_array = false;
  std::uint8_t params_bits = 0;
  bool dct_final = false;
  bool lossless_final = false;
  Filter filter = Filter::kNone;
  bool filter_seen = false;

  void SetValue(const std::string& key, const QPDFTokenizer::Token& token) {
    const auto type = token.getType();
    const std::string& value = token.getValue();
    if (key == "/Width") {
      if (type != QPDFTokenizer::tt_integer || width != 0) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image width");
      }
      width = PositiveInteger(value);
    } else if (key == "/Height") {
      if (type != QPDFTokenizer::tt_integer || height != 0) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image height");
      }
      height = PositiveInteger(value);
    } else if (key == "/BitsPerComponent") {
      SetBits(type, value);
    } else if (key == "/ColorSpace") {
      SetColorSpace(type, value);
    } else if (key == "/ImageMask") {
      SetImageMask(type, value);
    } else if (key == "/Filter") {
      SetFilter(type, value);
    } else if (key == "/Interpolate") {
      SetInterpolate(type);
    } else {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image parameter");
    }
  }

  void SetBits(QPDFTokenizer::token_type_e type, const std::string& value) {
    // A stencil may state its only valid depth, /BPC 1, before or after /IM.
    if (type != QPDFTokenizer::tt_integer || bits_seen || value.size() != 1 ||
        std::ranges::find(kInlineBitDepths, value[0] - '0') ==
            kInlineBitDepths.end() ||
        (stencil && value != "1")) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image bit depth");
    }
    bits_seen = true;
    bits = static_cast<std::size_t>(value[0] - '0');
  }

  // Interpolation is a rendering hint that leaves samples and colors unchanged.
  void SetInterpolate(QPDFTokenizer::token_type_e type) {
    if (type != QPDFTokenizer::tt_bool || interpolate_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image parameter");
    }
    interpolate_seen = true;
  }

  void SetColorSpace(QPDFTokenizer::token_type_e type,
                     const std::string& value) {
    if (type != QPDFTokenizer::tt_name || channels != 0 || named_space) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image color space");
    }
    channels = DeviceChannels(value);
    if (channels != 0) return;
    // Another name selects a color space resource, which the interpreter
    // resolves; the scanner then requires data that delimits itself.
    if (!InlineFullName(kInlineColorSpaces, value).empty()) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image color space");
    }
    named_space = true;
  }

  void BeginIndexed() {
    if (channels != 0 || named_space) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image color space");
    }
    channels = 1;
    indexed_space = true;
  }

  void SetIndexedBase(QPDFTokenizer::token_type_e type,
                      const std::string& value) {
    if (type != QPDFTokenizer::tt_name) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Indexed base");
    }
    indexed_base_channels = DeviceChannels(value);
    if (indexed_base_channels == 0) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Indexed base");
    }
  }

  void SetIndexedHigh(QPDFTokenizer::token_type_e type,
                      const std::string& value) {
    unsigned int high = 0;
    const auto [end, error] =
        std::from_chars(value.data(), value.data() + value.size(), high);
    if (type != QPDFTokenizer::tt_integer || error != std::errc() ||
        end != value.data() + value.size() || high > 255) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Indexed high value");
    }
    indexed_entries = static_cast<std::size_t>(high) + 1;
  }

  void SetIndexedLookup(QPDFTokenizer::token_type_e type,
                        const std::string& value) const {
    if (type != QPDFTokenizer::tt_string ||
        value.size() != indexed_entries * indexed_base_channels) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Indexed lookup");
    }
  }

  void SetImageMask(QPDFTokenizer::token_type_e type,
                    const std::string& value) {
    if (type != QPDFTokenizer::tt_bool || image_mask_seen ||
        (value != "true" && value != "false") ||
        (value == "true" &&
         (channels != 0 || named_space || (bits != 0 && bits != 1)))) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image mask");
    }
    image_mask_seen = true;
    if (value == "true") {
      stencil = true;
      channels = 1;
      bits = 1;
    }
  }

  void SetFilter(QPDFTokenizer::token_type_e type, const std::string& raw) {
    const std::string_view value = InlineFullName(kInlineFilters, raw);
    if (type != QPDFTokenizer::tt_name || filter_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter");
    }
    filter_seen = true;
    if (value == "/ASCIIHexDecode") {
      filter = Filter::kAsciiHex;
    } else if (value == "/ASCII85Decode") {
      filter = Filter::kAscii85;
    } else if (value == "/RunLengthDecode") {
      filter = Filter::kRunLength;
    } else if (value == "/FlateDecode") {
      filter = Filter::kFlate;
    } else if (value == "/LZWDecode") {
      filter = Filter::kLzw;
    } else if (value == "/DCTDecode") {
      filter = Filter::kDct;
      dct_final = true;
    } else {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter");
    }
  }

  void BeginFilterArray() {
    if (filter_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter");
    }
    filter_seen = true;
  }

  void BeginDecodeArray() {
    if (decode_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image Decode");
    }
    decode_seen = true;
  }

  void AddDecodeValue(QPDFTokenizer::token_type_e type) {
    if ((type != QPDFTokenizer::tt_integer && type != QPDFTokenizer::tt_real) ||
        decode_values >= 8) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image Decode");
    }
    ++decode_values;
  }

  void BeginParameters(bool array) {
    if (params_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image DecodeParms");
    }
    params_seen = true;
    params_array = array;
  }

  void SetNullParameters() { BeginParameters(false); }

  void AddParameter(const std::string& key, QPDFTokenizer::token_type_e type,
                    const std::string& value) {
    std::uint8_t bit = 0;
    if (key == "/Predictor") bit = 1;
    if (key == "/Columns") bit = 2;
    if (key == "/Colors") bit = 4;
    if (key == "/BitsPerComponent") bit = 8;
    if (key == "/EarlyChange") bit = 16;
    if (key == "/ColorTransform" && (value == "0" || value == "1")) {
      bit = 32;
    }
    if (type != QPDFTokenizer::tt_integer || bit == 0 ||
        (params_bits & bit) != 0) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image DecodeParms");
    }
    params_bits |= bit;
  }

  bool SetChainOuter(QPDFTokenizer::token_type_e type, const std::string& raw) {
    const std::string_view value = InlineFullName(kInlineFilters, raw);
    if (type != QPDFTokenizer::tt_name) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter chain");
    }
    if (value == "/ASCIIHexDecode") {
      filter = Filter::kAsciiHex;
    } else if (value == "/ASCII85Decode") {
      filter = Filter::kAscii85;
    } else if (value == "/RunLengthDecode") {
      filter = Filter::kRunLength;
    } else if (value == "/FlateDecode") {
      filter = Filter::kFlate;
      return true;
    } else if (value == "/LZWDecode") {
      filter = Filter::kLzw;
      return true;
    } else if (value == "/DCTDecode") {
      filter = Filter::kDct;
      dct_final = true;
      return true;
    } else {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter chain");
    }
    return false;
  }

  bool ChainFilterIsCompressed(QPDFTokenizer::token_type_e type,
                               const std::string& raw) {
    const std::string_view value = InlineFullName(kInlineFilters, raw);
    if (type != QPDFTokenizer::tt_name) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter chain");
    }
    if (value == "/ASCIIHexDecode" || value == "/ASCII85Decode" ||
        value == "/RunLengthDecode") {
      return false;
    }
    if (value == "/FlateDecode" || value == "/LZWDecode") {
      lossless_final = true;
      return true;
    }
    if (value == "/DCTDecode") {
      dct_final = true;
      return true;
    }
    if (value == "/CCITTFaxDecode" || value == "/JBIG2Decode") {
      lossless_final = true;
      return true;
    }
    throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter chain");
  }

  [[nodiscard]] std::size_t DataLength(const std::string& content,
                                       std::size_t start) const {
    ValidateHeader();
    const std::size_t remaining = content.size() - start;
    if (filter == Filter::kAsciiHex) {
      const std::size_t end = content.find('>', start);
      if (end == std::string::npos) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image end marker");
      }
      return end + 1 - start;
    }
    if (filter == Filter::kAscii85) {
      const std::size_t end = content.find("~>", start);
      if (end == std::string::npos) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image end marker");
      }
      return end + 2 - start;
    }
    if (filter == Filter::kRunLength) {
      std::size_t position = start;
      while (position < content.size()) {
        const auto control = static_cast<unsigned char>(content[position++]);
        if (control == 128) return position - start;
        const std::size_t count = control < 128 ? control + 1 : 1;
        if (count > content.size() - position) break;
        position += count;
      }
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image end marker");
    }
    if (filter == Filter::kFlate) return FlateLength(content, start);
    if (filter == Filter::kLzw) return LzwLength(content, start);
    if (filter == Filter::kDct) return JpegLength(content, start);
    if (width >
        (std::numeric_limits<std::size_t>::max() - 7) / (channels * bits)) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image data length");
    }
    const std::size_t row_bytes = ((width * channels * bits) + 7) / 8;
    if (height > remaining / row_bytes) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image data length");
    }
    return row_bytes * height;
  }

  void ValidateHeader() const {
    if (named_space) {
      ValidateNamedSpace();
      return;
    }
    if (width == 0 || height == 0 || channels == 0 || bits == 0 ||
        (bits != 8 && channels != 1) ||
        (dct_final && (bits != 8 || indexed_space)) ||
        (dct_final && params_seen &&
         ((params_bits != 32U && params_bits != 0) ||
          (params_array && filter == Filter::kDct) ||
          (!params_array && filter != Filter::kDct))) ||
        (!dct_final && (params_bits & 32U) != 0) ||
        (decode_seen && decode_values != channels * 2) ||
        (params_seen && filter == Filter::kNone)) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image header");
    }
  }

  // Without the component count, only filtered samples, whose filter finds
  // their end, and no channel-dependent /Decode or /DecodeParms qualify.
  void ValidateNamedSpace() const {
    if (width == 0 || height == 0 || bits == 0 || filter == Filter::kNone ||
        decode_seen || params_seen) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image header");
    }
  }
};

class InlineScanner {
 public:
  InlineScanner(const std::string& content, const StreamSegment& segment,
                std::size_t max_tokens, BufferInputSource* input,
                std::vector<LexicalSpan>* spans)
      : content_(content),
        segment_(segment),
        max_tokens_(max_tokens),
        input_(input),
        spans_(spans) {}

  void Consume(const QPDFTokenizer::Token& token, std::size_t end,
               std::size_t* previous_end) {
    const auto type = token.getType();
    if (type == QPDFTokenizer::tt_space || type == QPDFTokenizer::tt_comment) {
      return;
    }
    if (state_ == State::kFilterOuter || state_ == State::kFilterNext ||
        state_ == State::kFilterClose) {
      ConsumeFilter(token);
      return;
    }
    if (state_ == State::kDecodeValues) {
      if (type == QPDFTokenizer::tt_array_close) {
        state_ = State::kKey;
      } else {
        header_.AddDecodeValue(type);
      }
      return;
    }
    if (state_ == State::kIndexedKind || state_ == State::kIndexedBase ||
        state_ == State::kIndexedHigh || state_ == State::kIndexedLookup ||
        state_ == State::kIndexedClose) {
      ConsumeIndexed(token);
      return;
    }
    if (state_ == State::kParamsKey || state_ == State::kParamsValue ||
        state_ == State::kParamsArrayItem) {
      ConsumeParameters(token);
      return;
    }
    if (state_ == State::kEnd) {
      if (type != QPDFTokenizer::tt_word || token.getValue() != "EI") {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: missing EI");
      }
      state_ = State::kOutside;
    } else if (state_ == State::kKey) {
      if (type == QPDFTokenizer::tt_word && token.getValue() == "ID") {
        ReadData(end, previous_end);
      } else if (type == QPDFTokenizer::tt_name) {
        // An unknown key keeps an empty name and is rejected as a parameter.
        key_ = std::string(InlineFullName(kInlineKeys, token.getValue()));
        state_ = State::kValue;
      } else {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image header");
      }
    } else if (state_ == State::kValue) {
      ConsumeHeaderValue(token);
    } else if (type == QPDFTokenizer::tt_word && token.getValue() == "BI") {
      header_ = {};
      filter_count_ = 0;
      params_count_ = 0;
      params_dict_index_ = kMaxInlineFilterChain;
      state_ = State::kKey;
    }
  }

  [[nodiscard]] bool Complete() const { return state_ == State::kOutside; }

 private:
  enum class State : std::uint8_t {
    kOutside,
    kKey,
    kValue,
    kFilterOuter,
    kFilterNext,
    kFilterClose,
    kDecodeValues,
    kIndexedKind,
    kIndexedBase,
    kIndexedHigh,
    kIndexedLookup,
    kIndexedClose,
    kParamsKey,
    kParamsValue,
    kParamsArrayItem,
    kEnd,
  };

  void ConsumeHeaderValue(const QPDFTokenizer::Token& token) {
    if (key_ == "/Filter" && token.getType() == QPDFTokenizer::tt_array_open) {
      header_.BeginFilterArray();
      state_ = State::kFilterOuter;
    } else if (key_ == "/Decode" &&
               token.getType() == QPDFTokenizer::tt_array_open) {
      header_.BeginDecodeArray();
      state_ = State::kDecodeValues;
    } else if (key_ == "/DecodeParms" &&
               token.getType() == QPDFTokenizer::tt_dict_open) {
      header_.BeginParameters(false);
      state_ = State::kParamsKey;
    } else if (key_ == "/DecodeParms" &&
               token.getType() == QPDFTokenizer::tt_array_open) {
      header_.BeginParameters(true);
      state_ = State::kParamsArrayItem;
    } else if (key_ == "/DecodeParms" &&
               token.getType() == QPDFTokenizer::tt_null) {
      header_.SetNullParameters();
      state_ = State::kKey;
    } else if (key_ == "/ColorSpace" &&
               token.getType() == QPDFTokenizer::tt_array_open) {
      header_.BeginIndexed();
      state_ = State::kIndexedKind;
    } else {
      header_.SetValue(key_, token);
      state_ = State::kKey;
    }
  }

  void ConsumeIndexed(const QPDFTokenizer::Token& token) {
    const auto type = token.getType();
    const std::string& value = token.getValue();
    if (state_ == State::kIndexedKind) {
      if (type != QPDFTokenizer::tt_name ||
          InlineFullName(kInlineColorSpaces, value) != "/Indexed") {
        throw std::runtime_error(
            "UNSUPPORTED_INLINE_IMAGE: Indexed color space");
      }
      state_ = State::kIndexedBase;
    } else if (state_ == State::kIndexedBase) {
      header_.SetIndexedBase(type, value);
      state_ = State::kIndexedHigh;
    } else if (state_ == State::kIndexedHigh) {
      header_.SetIndexedHigh(type, value);
      state_ = State::kIndexedLookup;
    } else if (state_ == State::kIndexedLookup) {
      header_.SetIndexedLookup(type, value);
      state_ = State::kIndexedClose;
    } else if (type == QPDFTokenizer::tt_array_close) {
      state_ = State::kKey;
    } else {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: Indexed color space");
    }
  }

  void ConsumeParameters(const QPDFTokenizer::Token& token) {
    if (state_ == State::kParamsArrayItem) {
      if (token.getType() == QPDFTokenizer::tt_array_close) {
        state_ = State::kKey;
      } else if (token.getType() == QPDFTokenizer::tt_null &&
                 params_count_ < kMaxInlineFilterChain) {
        ++params_count_;
      } else if (token.getType() == QPDFTokenizer::tt_dict_open &&
                 params_count_ < kMaxInlineFilterChain &&
                 params_dict_index_ == kMaxInlineFilterChain) {
        params_dict_index_ = params_count_;
        state_ = State::kParamsKey;
      } else {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image DecodeParms");
      }
    } else if (state_ == State::kParamsKey) {
      if (token.getType() == QPDFTokenizer::tt_dict_close) {
        if (header_.params_array) {
          ++params_count_;
          state_ = State::kParamsArrayItem;
        } else {
          state_ = State::kKey;
        }
      } else if (token.getType() == QPDFTokenizer::tt_name) {
        param_key_ = token.getValue();
        state_ = State::kParamsValue;
      } else {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image DecodeParms");
      }
    } else {
      header_.AddParameter(param_key_, token.getType(), token.getValue());
      state_ = State::kParamsKey;
    }
  }

  void ConsumeFilter(const QPDFTokenizer::Token& token) {
    if (state_ == State::kFilterOuter) {
      const bool compressed =
          header_.SetChainOuter(token.getType(), token.getValue());
      filter_count_ = 1;
      state_ = compressed ? State::kFilterClose : State::kFilterNext;
    } else if (state_ == State::kFilterNext) {
      if (token.getType() == QPDFTokenizer::tt_array_close) {
        state_ = State::kKey;
      } else {
        if (filter_count_ >= kMaxInlineFilterChain) {
          throw std::runtime_error(
              "UNSUPPORTED_INLINE_IMAGE: image filter chain");
        }
        const bool compressed =
            header_.ChainFilterIsCompressed(token.getType(), token.getValue());
        ++filter_count_;
        state_ = compressed ? State::kFilterClose : State::kFilterNext;
      }
    } else if (token.getType() == QPDFTokenizer::tt_array_close) {
      state_ = State::kKey;
    } else {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image filter chain");
    }
  }

  void AddSpan(std::size_t start, std::size_t length, const std::string& kind) {
    if (spans_->size() >= max_tokens_) {
      throw std::runtime_error("RESOURCE_LIMIT: content tokens");
    }
    spans_->push_back({.object_number = segment_.object_number,
                       .generation = segment_.generation,
                       .offset = start,
                       .length = length,
                       .kind = kind,
                       .raw = content_.substr(start, length)});
  }

  void ReadData(std::size_t end, std::size_t* previous_end) {
    if (end >= content_.size() || !IsWhite(content_[end])) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image header");
    }
    const std::size_t data_start = end + 1;
    if (header_.params_array &&
        (filter_count_ < 2 || params_count_ != filter_count_ ||
         (params_dict_index_ != filter_count_ - 1 &&
          params_dict_index_ != kMaxInlineFilterChain) ||
         (!header_.dct_final && !header_.lossless_final))) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: image DecodeParms");
    }
    const std::size_t length = header_.DataLength(content_, data_start);
    const std::size_t data_end = data_start + length;
    if (data_end >= content_.size() || !IsWhite(content_[data_end])) {
      throw std::runtime_error(
          "UNSUPPORTED_INLINE_IMAGE: missing EI separator");
    }
    AddSpan(end, 1, "space");
    AddSpan(data_start, length, "inline_image");
    input_->seek(static_cast<qpdf_offset_t>(data_end), SEEK_SET);
    *previous_end = data_end;
    state_ = State::kEnd;
  }

  const std::string& content_;
  const StreamSegment& segment_;
  std::size_t max_tokens_;
  BufferInputSource* input_;
  std::vector<LexicalSpan>* spans_;
  State state_ = State::kOutside;
  std::size_t filter_count_ = 0;
  std::size_t params_count_ = 0;
  std::size_t params_dict_index_ = kMaxInlineFilterChain;
  InlineHeader header_;
  std::string key_;
  std::string param_key_;
};

// Tokenizes one content stream on its own: viewers treat the boundary between
// the streams of a Contents array as whitespace. Returns true after an inline
// image's BI operator when stop_at_inline_image is set.
bool ScanSegment(const std::string& decoded, const StreamSegment& segment,
                 std::size_t max_tokens, bool stop_at_inline_image,
                 std::vector<LexicalSpan>* spans) {
  const std::string content =
      decoded.substr(segment.start, segment.end - segment.start);
  BufferInputSource input("content stream", content);
  QPDFTokenizer tokenizer;
  tokenizer.allowEOF();
  tokenizer.includeIgnorable();
  std::size_t previous_end = 0;
  InlineScanner inline_scanner(content, segment, max_tokens, &input, spans);
  while (true) {
    const QPDFTokenizer::Token token =
        tokenizer.readToken(input, "content stream", true);
    const QPDFTokenizer::token_type_e type = token.getType();
    if (type == QPDFTokenizer::tt_eof) {
      if (!inline_scanner.Complete()) {
        throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: missing EI");
      }
      break;
    }
    if (type == QPDFTokenizer::tt_bad) {
      throw std::runtime_error("MALFORMED_INPUT: invalid content token");
    }
    const bool inline_image =
        type == QPDFTokenizer::tt_word && token.getValue() == "BI";
    const auto start = static_cast<std::size_t>(input.getLastOffset());
    const auto end = static_cast<std::size_t>(input.tell());
    if (start != previous_end || end < start || end > content.size()) {
      throw std::runtime_error(
          "MALFORMED_INPUT: token offsets are inconsistent");
    }
    if (spans->size() >= max_tokens) {
      throw std::runtime_error("RESOURCE_LIMIT: content tokens");
    }
    spans->push_back({.object_number = segment.object_number,
                      .generation = segment.generation,
                      .offset = start,
                      .length = end - start,
                      .kind = TokenKind(type),
                      .raw = content.substr(start, end - start)});
    previous_end = end;
    if (inline_image && stop_at_inline_image) return true;
    inline_scanner.Consume(token, end, &previous_end);
  }
  if (previous_end != content.size()) {
    throw std::runtime_error("MALFORMED_INPUT: unscanned content bytes");
  }
  return false;
}

}  // namespace

std::string DecodeStream(QPDFObjectHandle object,
                         std::size_t max_decoded_bytes) {
  if (!object.isStream()) {
    throw std::invalid_argument("referenced object is not a stream");
  }
  LimitedBuffer sink(max_decoded_bytes);
  bool filtering_attempted = false;
  bool decoded = false;
  try {
    decoded = object.pipeStreamData(&sink, &filtering_attempted, 0,
                                    qpdf_dl_specialized);
  } catch (const std::exception&) {
    if (sink.LimitExceeded()) {
      throw std::runtime_error("RESOURCE_LIMIT: decoded stream bytes");
    }
    throw std::runtime_error("MALFORMED_INPUT: content stream decode failed");
  }
  // qpdf may catch the pipeline's exception for unfiltered data and report
  // failure instead of rethrowing it.
  if (sink.LimitExceeded()) {
    throw std::runtime_error("RESOURCE_LIMIT: decoded stream bytes");
  }
  // qpdf passes raw bytes through without filtering when it cannot decode a
  // filter, so a false filtering_attempted means the bytes are still encoded.
  if (!decoded || !filtering_attempted) {
    throw std::runtime_error(
        "UNSUPPORTED_FILTER: content stream decode failed");
  }
  return sink.Content();
}

DecodedPage DecodePageContents(const QPDFObjectHandle& page,
                               std::size_t max_decoded_bytes,
                               std::size_t max_streams) {
  DecodedPage result;
  const QPDFObjectHandle contents = page.getKey("/Contents");
  if (contents.isNull()) {
    return result;
  }
  std::vector<QPDFObjectHandle> streams;
  if (contents.isArray()) {
    streams = contents.getArrayAsVector();
  } else {
    streams.push_back(contents);
  }
  if (streams.size() > max_streams) {
    throw std::runtime_error("RESOURCE_LIMIT: page content streams");
  }
  for (const QPDFObjectHandle& stream : streams) {
    if (!stream.isIndirect() || !stream.isStream()) {
      throw std::runtime_error(
          "MALFORMED_INPUT: page content is not an indirect stream");
    }
    const std::size_t start = result.decoded.size();
    result.decoded += DecodeStream(stream, max_decoded_bytes - start);
    const QPDFObjGen ref = stream.getObjGen();
    result.segments.push_back({.object_number = ref.getObj(),
                               .generation = ref.getGen(),
                               .start = start,
                               .end = result.decoded.size()});
  }
  return result;
}

std::vector<LexicalSpan> ScanDecoded(const std::string& decoded,
                                     const std::vector<StreamSegment>& segments,
                                     std::size_t max_tokens,
                                     bool* stopped_at_inline_image) {
  std::size_t covered = 0;
  for (const StreamSegment& segment : segments) {
    if (segment.start != covered || segment.end < segment.start) {
      break;
    }
    covered = segment.end;
  }
  if (covered != decoded.size() ||
      (!segments.empty() && segments.back().end != covered)) {
    throw std::runtime_error(
        "MALFORMED_INPUT: content streams do not cover decoded bytes");
  }
  const bool stop_at_inline_image = stopped_at_inline_image != nullptr;
  bool stopped = false;
  std::vector<LexicalSpan> spans;
  for (const StreamSegment& segment : segments) {
    stopped =
        ScanSegment(decoded, segment, max_tokens, stop_at_inline_image, &spans);
    if (stopped) break;
  }
  if (stop_at_inline_image) {
    *stopped_at_inline_image = stopped;
  }
  return spans;
}

}  // namespace nvert_native
