// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "tests/cpp/test_pdf.h"

#include <cstddef>
#include <string>
#include <utility>
#include <vector>

#include <qpdf/QPDFObjectHandle.hh>
#include <qpdf/QPDFPageDocumentHelper.hh>
#include <qpdf/QPDFPageObjectHelper.hh>

#include "nvert_native/interpret.h"

namespace nvert_native::testing {

TestPdf::TestPdf() { pdf_.emptyPDF(); }

QPDFObjectHandle TestPdf::Parse(const std::string& text) {
  return QPDFObjectHandle::parse(&pdf_, text);
}

QPDFObjectHandle TestPdf::Stream(const std::string& data,
                                 const std::string& dictionary) {
  QPDFObjectHandle stream = pdf_.newStream(data);
  for (const auto& [key, value] : Parse(dictionary).getDictAsMap()) {
    stream.getDict().replaceKey(key, value);
  }
  return stream;
}

QPDFObjectHandle TestPdf::AddPage(const std::vector<std::string>& contents,
                                  const QPDFObjectHandle& resources) {
  QPDFObjectHandle page = pdf_.makeIndirectObject(
      Parse("<< /Type /Page /MediaBox [0 0 100 100] >>"));
  page.replaceKey("/Resources", resources);
  if (contents.size() == 1) {
    page.replaceKey("/Contents", Stream(contents.front()));
  } else if (!contents.empty()) {
    QPDFObjectHandle array = QPDFObjectHandle::newArray();
    for (const std::string& data : contents) {
      array.appendItem(Stream(data));
    }
    page.replaceKey("/Contents", array);
  }
  QPDFPageDocumentHelper(pdf_).addPage(QPDFPageObjectHelper(page), false);
  return page;
}

QPDFObjectHandle TestPdf::AddPage(const std::vector<std::string>& contents) {
  return AddPage(contents, QPDFObjectHandle::newDictionary());
}

PageInterpretation TestPdf::Interpret(std::size_t page_index) {
  return Interpret(DefaultLimits(), page_index);
}

PageInterpretation TestPdf::Interpret(const InterpretLimits& limits,
                                      std::size_t page_index) {
  return std::move(InterpretPages(pdf_, {page_index}, limits).front());
}

InterpretLimits DefaultLimits() {
  return {.max_decoded_bytes = 1 << 20,
          .max_tokens = 10'000,
          .max_streams = 8,
          .max_stack_depth = 16,
          .max_operands = 32,
          .max_form_depth = 4,
          .max_invocations = 16};
}

std::string Raw(const PageInterpretation& page, std::size_t span) {
  return page.spans.at(span).raw;
}

std::vector<std::string> BlockerCodes(const PageInterpretation& page) {
  std::vector<std::string> codes;
  codes.reserve(page.blockers.size());
  for (const Blocker& blocker : page.blockers) {
    codes.push_back(blocker.code);
  }
  return codes;
}

}  // namespace nvert_native::testing
