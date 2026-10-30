cmake_minimum_required(VERSION 3.27...4.4)
project(nvert_native LANGUAGES CXX)

option(NVERT_NATIVE_PYTHON "Build the Python extension module" ON)
option(NVERT_NATIVE_TESTS "Build the GoogleTest unit tests" OFF)
option(NVERT_NATIVE_WERROR "Treat compiler warnings as errors" OFF)
option(NVERT_NATIVE_COVERAGE "Instrument with clang source-based coverage" OFF)
option(NVERT_NATIVE_LIBFUZZER "Build the content scanner libFuzzer target" OFF)
set(NVERT_NATIVE_SANITIZERS "" CACHE STRING "Comma-separated -fsanitize list")

set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

find_package(ZLIB REQUIRED)
if(WIN32)
  find_package(qpdf 12.4.2 EXACT CONFIG REQUIRED)
  find_package(lcms2 2.19 EXACT CONFIG REQUIRED)
  set(NVERT_QPDF_TARGET qpdf::libqpdf)
  set(NVERT_LCMS2_TARGET lcms2::lcms2)
else()
  find_package(PkgConfig REQUIRED)
  pkg_check_modules(QPDF REQUIRED IMPORTED_TARGET libqpdf=12.4.2)
  pkg_check_modules(LCMS2 REQUIRED IMPORTED_TARGET lcms2=2.19)
  set(NVERT_QPDF_TARGET PkgConfig::QPDF)
  set(NVERT_LCMS2_TARGET PkgConfig::LCMS2)
endif()

add_library(nvert_native_options INTERFACE)
target_compile_features(nvert_native_options INTERFACE cxx_std_20)
if(MSVC)
  target_compile_options(nvert_native_options INTERFACE /W4)
else()
  target_compile_options(nvert_native_options INTERFACE -Wall -Wextra -Wpedantic)
endif()
if(NVERT_NATIVE_WERROR)
  target_compile_options(nvert_native_options INTERFACE $<IF:$<BOOL:${MSVC}>,/WX,-Werror>)
endif()
if(NVERT_NATIVE_COVERAGE)
  target_compile_options(nvert_native_options INTERFACE
    -fprofile-instr-generate -fcoverage-mapping -O0)
  target_link_options(nvert_native_options INTERFACE -fprofile-instr-generate)
endif()
if(NVERT_NATIVE_SANITIZERS)
  target_compile_options(nvert_native_options INTERFACE
    -fsanitize=${NVERT_NATIVE_SANITIZERS} -fno-omit-frame-pointer -fno-sanitize-recover=all)
  target_link_options(nvert_native_options INTERFACE -fsanitize=${NVERT_NATIVE_SANITIZERS})
endif()

add_library(nvert_native_engine STATIC
  src/nvert_native/color.cc
  src/nvert_native/interpret.cc
  src/nvert_native/memory.cc
  src/nvert_native/scan.cc
)
set_target_properties(nvert_native_engine PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_include_directories(nvert_native_engine PUBLIC src)
target_link_libraries(nvert_native_engine PUBLIC ${NVERT_QPDF_TARGET} ${NVERT_LCMS2_TARGET} ZLIB::ZLIB nvert_native_options)

if(NVERT_NATIVE_PYTHON)
  find_package(Python 3.14 REQUIRED COMPONENTS Interpreter Development.Module)
  find_package(nanobind CONFIG REQUIRED)
  nanobind_add_module(_core NB_STATIC src/nvert_native/core.cc)
  target_link_libraries(_core PRIVATE nvert_native_engine ${NVERT_LCMS2_TARGET})
  install(TARGETS _core LIBRARY DESTINATION nvert_native)
endif()

if(NVERT_NATIVE_TESTS)
  include(FetchContent)
  FetchContent_Declare(
    googletest
    URL https://github.com/google/googletest/releases/download/v1.17.0/googletest-1.17.0.tar.gz
    URL_HASH SHA256=65fab701d9829d38cb77c14acdc431d2108bfdbf8979e40eb8ae567edf10b27c
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
  )
  set(INSTALL_GTEST OFF CACHE BOOL "" FORCE)
  set(BUILD_GMOCK OFF CACHE BOOL "" FORCE)
  FetchContent_MakeAvailable(googletest)

  enable_testing()
  add_executable(nvert_native_tests
    tests/cpp/appearance_test.cc
    tests/cpp/color_space_test.cc
    tests/cpp/color_test.cc
    tests/cpp/geometry_test.cc
    tests/cpp/interpret_test.cc
    tests/cpp/invocation_test.cc
    tests/cpp/memory_test.cc
    tests/cpp/scan_test.cc
    tests/cpp/test_pdf.cc
  )
  target_include_directories(nvert_native_tests PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
  target_link_libraries(nvert_native_tests PRIVATE nvert_native_engine GTest::gtest_main)
  include(GoogleTest)
  gtest_discover_tests(nvert_native_tests)
  add_executable(nvert_native_scan_fuzz tests/cpp/fuzz_driver.cc tests/cpp/scan_fuzz.cc)
  target_link_libraries(nvert_native_scan_fuzz PRIVATE nvert_native_engine)
  # A short deterministic mutation run; cpp-fuzz runs longer campaigns.
  add_test(NAME ScanFuzzSmoke COMMAND nvert_native_scan_fuzz 5000)
endif()
if(NVERT_NATIVE_LIBFUZZER)
  add_executable(nvert_native_scan_libfuzzer tests/cpp/scan_fuzz.cc)
  target_compile_options(nvert_native_scan_libfuzzer PRIVATE -fsanitize=fuzzer)
  target_link_options(nvert_native_scan_libfuzzer PRIVATE -fsanitize=fuzzer)
  target_link_libraries(nvert_native_scan_libfuzzer PRIVATE nvert_native_engine)
endif()
