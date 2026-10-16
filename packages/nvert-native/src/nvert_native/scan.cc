// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/scan.h"

#include <algorithm>
#include <cstddef>
#include <exception>
#include <stdexcept>
#include <string>
#include <utility>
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

// Splits token byte ranges into spans owned by content stream segments.
class SpanBuilder {
 public:
  SpanBuilder(const std::string& decoded,
              const std::vector<StreamSegment>& segments,
              std::size_t max_tokens)
      : decoded_(decoded), segments_(segments), max_tokens_(max_tokens) {}

  // Adds one token. Only whitespace may continue into the next stream.
  void Add(std::size_t start, std::size_t end, const std::string& kind,
           bool splittable) {
    SkipEndedSegments(start);
    std::size_t cursor = start;
    while (cursor < end) {
      if (segment_ == segments_.size()) {
        throw std::runtime_error("MALFORMED_INPUT: token has no owning stream");
      }
      const StreamSegment& segment = segments_[segment_];
      const std::size_t piece_end = std::min(end, segment.end);
      if (piece_end < end && !splittable) {
        throw std::runtime_error(
            "MALFORMED_INPUT: token crosses content stream boundary");
      }
      if (spans_.size() >= max_tokens_) {
        throw std::runtime_error("RESOURCE_LIMIT: content tokens");
      }
      spans_.push_back({.object_number = segment.object_number,
                        .generation = segment.generation,
                        .offset = cursor - segment.start,
                        .length = piece_end - cursor,
                        .kind = kind,
                        .raw = decoded_.substr(cursor, piece_end - cursor)});
      cursor = piece_end;
      SkipEndedSegments(cursor);
    }
  }

  std::vector<LexicalSpan> Release() { return std::move(spans_); }

 private:
  void SkipEndedSegments(std::size_t position) {
    while (segment_ < segments_.size() && position >= segments_[segment_].end) {
      ++segment_;
    }
  }

  const std::string& decoded_;
  const std::vector<StreamSegment>& segments_;
  std::size_t max_tokens_;
  std::size_t segment_ = 0;
  std::vector<LexicalSpan> spans_;
};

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
  BufferInputSource input("content stream", decoded);
  QPDFTokenizer tokenizer;
  tokenizer.allowEOF();
  tokenizer.includeIgnorable();
  SpanBuilder builder(decoded, segments, max_tokens);
  std::size_t previous_end = 0;
  if (stopped_at_inline_image != nullptr) {
    *stopped_at_inline_image = false;
  }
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
    if (inline_image && stopped_at_inline_image == nullptr) {
      throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: lexical scan");
    }
    const auto start = static_cast<std::size_t>(input.getLastOffset());
    const auto end = static_cast<std::size_t>(input.tell());
    if (start != previous_end || end < start || end > decoded.size()) {
      throw std::runtime_error(
          "MALFORMED_INPUT: token offsets are inconsistent");
    }
    builder.Add(start, end, TokenKind(type), type == QPDFTokenizer::tt_space);
    previous_end = end;
    if (inline_image) {
      *stopped_at_inline_image = true;
      return builder.Release();
    }
  }
  if (previous_end != decoded.size()) {
    throw std::runtime_error("MALFORMED_INPUT: unscanned content bytes");
  }
  return builder.Release();
}

}  // namespace nvert_native
