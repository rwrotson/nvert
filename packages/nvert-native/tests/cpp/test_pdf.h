// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef PACKAGES_NVERT_NATIVE_TESTS_CPP_TEST_PDF_H_
#define PACKAGES_NVERT_NATIVE_TESTS_CPP_TEST_PDF_H_

#include <cstddef>
#include <string>
#include <vector>

#include <qpdf/QPDF.hh>
#include <qpdf/QPDFObjectHandle.hh>

#include "nvert_native/interpret.h"

namespace nvert_native::testing {

// Builds small in-memory PDFs for native unit tests.
class TestPdf {
 public:
  TestPdf();

  QPDF& Pdf() { return pdf_; }

  // Parses a PDF object, resolving "N 0 R" references in this document.
  QPDFObjectHandle Parse(const std::string& text);

  // Creates an indirect stream with the given data and dictionary entries.
  QPDFObjectHandle Stream(const std::string& data,
                          const std::string& dictionary = "<< >>");

  // Adds a page with no Contents for an empty list, a single stream for one
  // element, and a Contents array otherwise.
  QPDFObjectHandle AddPage(const std::vector<std::string>& contents,
                           const QPDFObjectHandle& resources);
  QPDFObjectHandle AddPage(const std::vector<std::string>& contents);

  // Interprets one page with generous default limits.
  PageInterpretation Interpret(std::size_t page_index = 0);
  PageInterpretation Interpret(const InterpretLimits& limits,
                               std::size_t page_index = 0);

 private:
  QPDF pdf_;
};

// Default limits used by the tests.
InterpretLimits DefaultLimits();

// Returns the raw bytes of one span.
std::string Raw(const PageInterpretation& page, std::size_t span);

// Returns the blocker codes of a page in order.
std::vector<std::string> BlockerCodes(const PageInterpretation& page);

}  // namespace nvert_native::testing

#endif  // PACKAGES_NVERT_NATIVE_TESTS_CPP_TEST_PDF_H_
