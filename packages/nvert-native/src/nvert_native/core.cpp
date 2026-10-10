#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <qpdf/QPDF.hh>
#include <lcms2.h>

#include <cstddef>
#include <string>

namespace nb = nanobind;

struct ReaderSummary {
    std::string pdf_version;
    std::size_t page_count;
    std::size_t approximate_object_count;
    bool encrypted;
    std::string qpdf_version;
    int lcms_version;
};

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

NB_MODULE(_core, module) {
    nb::class_<ReaderSummary>(module, "ReaderSummary")
        .def_ro("pdf_version", &ReaderSummary::pdf_version)
        .def_ro("page_count", &ReaderSummary::page_count)
        .def_ro("approximate_object_count", &ReaderSummary::approximate_object_count)
        .def_ro("encrypted", &ReaderSummary::encrypted)
        .def_ro("qpdf_version", &ReaderSummary::qpdf_version)
        .def_ro("lcms_version", &ReaderSummary::lcms_version);
    module.def("inspect_file", &inspect_file, nb::arg("path"));
}
