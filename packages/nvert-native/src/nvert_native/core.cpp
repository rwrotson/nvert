#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/vector.h>
#include <qpdf/BufferInputSource.hh>
#include <qpdf/QPDF.hh>
#include <qpdf/QPDFTokenizer.hh>
#include <qpdf/Pipeline.hh>
#include <lcms2.h>

#include <algorithm>
#include <cstddef>
#include <stdexcept>
#include <string>
#include <vector>

namespace nb = nanobind;

struct ReaderSummary {
    std::string pdf_version;
    std::size_t page_count;
    std::size_t approximate_object_count;
    bool encrypted;
    std::string qpdf_version;
    int lcms_version;
};

struct LexicalSpan {
    int object_number;
    int generation;
    std::size_t offset;
    std::size_t length;
    std::string kind;
    std::string raw;
};

struct StreamSegment {
    int object_number;
    int generation;
    std::size_t start;
    std::size_t end;
};

class LimitedBuffer final: public Pipeline {
  public:
    explicit LimitedBuffer(std::size_t limit) : Pipeline("nvert bounded decoded stream", nullptr), limit(limit) {}

    void write(const unsigned char* data, std::size_t length) override {
        if (length > limit - content.size()) {
            limit_exceeded = true;
            throw std::runtime_error("RESOURCE_LIMIT: decoded stream bytes");
        }
        content.append(reinterpret_cast<const char*>(data), length);
    }

    void finish() override {}

    std::string content;
    bool limit_exceeded = false;

  private:
    std::size_t limit;
};

std::string token_kind(QPDFTokenizer::token_type_e type) {
    switch (type) {
    case QPDFTokenizer::tt_bad: return "bad";
    case QPDFTokenizer::tt_array_close: return "array_close";
    case QPDFTokenizer::tt_array_open: return "array_open";
    case QPDFTokenizer::tt_brace_close: return "brace_close";
    case QPDFTokenizer::tt_brace_open: return "brace_open";
    case QPDFTokenizer::tt_dict_close: return "dict_close";
    case QPDFTokenizer::tt_dict_open: return "dict_open";
    case QPDFTokenizer::tt_integer: return "integer";
    case QPDFTokenizer::tt_name: return "name";
    case QPDFTokenizer::tt_real: return "real";
    case QPDFTokenizer::tt_string: return "string";
    case QPDFTokenizer::tt_null: return "null";
    case QPDFTokenizer::tt_bool: return "bool";
    case QPDFTokenizer::tt_word: return "word";
    case QPDFTokenizer::tt_eof: return "eof";
    case QPDFTokenizer::tt_space: return "space";
    case QPDFTokenizer::tt_comment: return "comment";
    case QPDFTokenizer::tt_inline_image: return "inline_image";
    }
    throw std::runtime_error("unknown qpdf token type");
}

ReaderSummary inspect_file(const std::string& path) {
    QPDF pdf;
    pdf.setAttemptRecovery(false);
    pdf.processFile(path.c_str());
    return ReaderSummary{
        pdf.getPDFVersion(),
        pdf.getAllPages().size(),
        pdf.getObjectCount(),
        pdf.isEncrypted(),
        QPDF::QPDFVersion(),
        cmsGetEncodedCMMversion(),
    };
}

std::string decode_stream(QPDFObjectHandle object, std::size_t max_decoded_bytes) {
    if (!object.isStream()) {
        throw std::invalid_argument("referenced object is not a stream");
    }
    LimitedBuffer sink(max_decoded_bytes);
    bool filtering_attempted = false;
    bool decoded_successfully = object.pipeStreamData(&sink, &filtering_attempted, 0, qpdf_dl_specialized);
    if (sink.limit_exceeded) {
        throw std::runtime_error("RESOURCE_LIMIT: decoded stream bytes");
    }
    if (!decoded_successfully) {
        throw std::runtime_error("UNSUPPORTED_FILTER: content stream decode failed");
    }
    return sink.content;
}

std::vector<LexicalSpan> scan_decoded(
    std::string const& decoded,
    std::vector<StreamSegment> const& segments,
    std::size_t max_tokens
) {
    BufferInputSource input("content stream", decoded);
    QPDFTokenizer tokenizer;
    tokenizer.allowEOF();
    tokenizer.includeIgnorable();
    std::vector<LexicalSpan> spans;
    std::size_t previous_end = 0;
    std::size_t segment_index = 0;
    while (true) {
        auto token = tokenizer.readToken(input, "content stream");
        if (token.getType() == QPDFTokenizer::tt_eof) {
            break;
        }
        if (token.getType() == QPDFTokenizer::tt_bad) {
            throw std::runtime_error("MALFORMED_INPUT: invalid content token");
        }
        if (token.getType() == QPDFTokenizer::tt_word && token.getValue() == "BI") {
            throw std::runtime_error("UNSUPPORTED_INLINE_IMAGE: lexical scan");
        }
        auto start = static_cast<std::size_t>(input.getLastOffset());
        auto end = static_cast<std::size_t>(input.tell());
        if (start != previous_end || end < start || end > decoded.size()) {
            throw std::runtime_error("MALFORMED_INPUT: token offsets are inconsistent");
        }
        while (segment_index < segments.size() && start >= segments[segment_index].end) {
            ++segment_index;
        }
        if (segment_index == segments.size()) {
            throw std::runtime_error("MALFORMED_INPUT: token has no owning stream");
        }
        auto cursor = start;
        while (cursor < end) {
            if (segment_index == segments.size()) {
                throw std::runtime_error("MALFORMED_INPUT: token has no owning stream");
            }
            auto const& segment = segments[segment_index];
            auto piece_end = std::min(end, segment.end);
            if (piece_end < end && token.getType() != QPDFTokenizer::tt_space) {
                throw std::runtime_error("MALFORMED_INPUT: token crosses content stream boundary");
            }
            if (spans.size() >= max_tokens) {
                throw std::runtime_error("RESOURCE_LIMIT: content tokens");
            }
            spans.push_back(LexicalSpan{
                segment.object_number,
                segment.generation,
                cursor - segment.start,
                piece_end - cursor,
                token_kind(token.getType()),
                decoded.substr(cursor, piece_end - cursor),
            });
            cursor = piece_end;
            while (segment_index < segments.size() && cursor >= segments[segment_index].end) {
                ++segment_index;
            }
        }
        previous_end = end;
    }
    if (previous_end != decoded.size()) {
        throw std::runtime_error("MALFORMED_INPUT: unscanned content bytes");
    }
    return spans;
}

std::vector<LexicalSpan> scan_stream(
    const std::string& path,
    int object_number,
    int generation,
    std::size_t max_decoded_bytes,
    std::size_t max_tokens
) {
    if (object_number <= 0 || generation < 0 || max_decoded_bytes == 0 || max_tokens == 0) {
        throw std::invalid_argument("invalid stream reference or scan limit");
    }
    QPDF pdf;
    pdf.setAttemptRecovery(false);
    pdf.processFile(path.c_str());
    auto decoded = decode_stream(pdf.getObject(object_number, generation), max_decoded_bytes);
    return scan_decoded(
        decoded,
        {{object_number, generation, 0, decoded.size()}},
        max_tokens
    );
}

std::vector<LexicalSpan> scan_page_contents(
    const std::string& path,
    std::size_t page_index,
    std::size_t max_decoded_bytes,
    std::size_t max_tokens,
    std::size_t max_streams
) {
    if (max_decoded_bytes == 0 || max_tokens == 0 || max_streams == 0) {
        throw std::invalid_argument("scan limits must be positive");
    }
    QPDF pdf;
    pdf.setAttemptRecovery(false);
    pdf.processFile(path.c_str());
    auto pages = pdf.getAllPages();
    if (page_index >= pages.size()) {
        throw std::invalid_argument("page index is outside the document");
    }
    auto contents = pages[page_index].getKey("/Contents");
    if (contents.isNull()) {
        return {};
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
    std::string decoded;
    std::vector<StreamSegment> segments;
    for (auto const& stream : streams) {
        if (!stream.isIndirect() || !stream.isStream()) {
            throw std::runtime_error("MALFORMED_INPUT: page content is not an indirect stream");
        }
        auto start = decoded.size();
        decoded += decode_stream(stream, max_decoded_bytes - start);
        auto ref = stream.getObjGen();
        segments.push_back({ref.getObj(), ref.getGen(), start, decoded.size()});
    }
    return scan_decoded(decoded, segments, max_tokens);
}

NB_MODULE(_core, module) {
    nb::class_<ReaderSummary>(module, "ReaderSummary")
        .def_ro("pdf_version", &ReaderSummary::pdf_version)
        .def_ro("page_count", &ReaderSummary::page_count)
        .def_ro("approximate_object_count", &ReaderSummary::approximate_object_count)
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
    module.def("inspect_file", &inspect_file, nb::arg("path"));
    module.def(
        "scan_stream",
        &scan_stream,
        nb::arg("path"),
        nb::arg("object_number"),
        nb::arg("generation"),
        nb::arg("max_decoded_bytes"),
        nb::arg("max_tokens")
    );
    module.def(
        "scan_page_contents",
        &scan_page_contents,
        nb::arg("path"),
        nb::arg("page_index"),
        nb::arg("max_decoded_bytes"),
        nb::arg("max_tokens"),
        nb::arg("max_streams")
    );
}
