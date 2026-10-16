// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/scan.h"

#include <cstddef>
#include <exception>
#include <stdexcept>
#include <string>
#include <vector>

#include <qpdf/BufferInputSource.hh>
#include <qpdf/Constants.h>
#include <qpdf/Pipeline.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFTokenizer.hh>

namespace nvert_native {
namespace {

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
    // The scanner handles bad tokens and EOF before naming a token, and never
    // requests inline image data.
    case QPDFTokenizer::tt_bad:
    case QPDFTokenizer::tt_eof:
    case QPDFTokenizer::tt_inline_image:
      break;
  }
  throw std::runtime_error("MALFORMED_INPUT: unexpected token type");
}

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
  while (true) {
    const QPDFTokenizer::Token token =
        tokenizer.readToken(input, "content stream", true);
    const QPDFTokenizer::token_type_e type = token.getType();
    if (type == QPDFTokenizer::tt_eof) {
      break;
    }
    if (type == QPDFTokenizer::tt_bad) {
      throw std::runtime_error("MALFORMED_INPUT: invalid content token");
    }
    const bool inline_image =
        type == QPDFTokenizer::tt_word && token.getValue() == "BI";
    if (inline_image && !stop_at_inline_image) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: lexical scan");
    }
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
    if (inline_image) {
      return true;
    }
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
