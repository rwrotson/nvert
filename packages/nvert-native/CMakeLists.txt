cmake_minimum_required(VERSION 3.27...4.4)
project(nvert_native LANGUAGES CXX)

find_package(Python 3.14 REQUIRED COMPONENTS Interpreter Development.Module)
find_package(nanobind CONFIG REQUIRED)
find_package(PkgConfig REQUIRED)
pkg_check_modules(QPDF REQUIRED IMPORTED_TARGET libqpdf>=12.4.2)
pkg_check_modules(LCMS2 REQUIRED IMPORTED_TARGET lcms2>=2.19)

nanobind_add_module(_core NB_STATIC src/nvert_native/core.cpp)
target_compile_features(_core PRIVATE cxx_std_20)
target_link_libraries(_core PRIVATE PkgConfig::QPDF PkgConfig::LCMS2)

if(MSVC)
  target_compile_options(_core PRIVATE /W4)
else()
  target_compile_options(_core PRIVATE -Wall -Wextra -Wpedantic)
endif()

install(TARGETS _core LIBRARY DESTINATION nvert_native)
