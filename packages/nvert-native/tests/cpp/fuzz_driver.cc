// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

// Deterministic mutation driver for toolchains without libFuzzer. Usage:
//   nvert_native_scan_fuzz [iterations [seed]]
//   nvert_native_scan_fuzz FILE...   (replay inputs, such as libFuzzer crashes)

#include <array>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <exception>
#include <fstream>
#include <iostream>
#include <iterator>
#include <random>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include <qpdf/Pl_Flate.hh>
#include <qpdf/Pl_String.hh>

extern "C" int LLVMFuzzerTestOneInput(const std::uint8_t* data,
                                      std::size_t size);

namespace {

constexpr std::size_t kMaxInputBytes = 4096;

int Run(const std::string& input) {
  return LLVMFuzzerTestOneInput(
      reinterpret_cast<const std::uint8_t*>(input.data()), input.size());
}

std::string Deflate(const std::string& samples) {
  std::string compressed;
  Pl_String sink("compressed", nullptr, compressed);
  Pl_Flate deflate("deflate", &sink, Pl_Flate::a_deflate);
  deflate.writeString(samples);
  deflate.finish();
  return compressed;
}

std::vector<std::string> Seeds() {
  return {
      "0.2 g BI /W 2 /H 1 /CS /G /BPC 8 ID ab EI 0 0 1 1 re f",
      "BI /W 1 /H 1 /CS /RGB /BPC 8 /F /AHx ID 0a0b0c> EI",
      "BI /W 1 /H 1 /CS /G /BPC 8 /F [/A85 /RL] ID !<E~> EI",
      "BI /W 3 /H 2 /CS /G /BPC 1 /F /RL ID \x01\xa5\x5f\x80 EI Q",
      "BI /W 2 /H 1 /CS /G /BPC 8 /F /Fl ID " + Deflate("xy") + " EI",
      "BI /W 6 /H 1 /CS /G /BPC 8 /F /LZW ID \x80\x1e\x0f\x30\x28\x14\x04 EI",
  };
}

std::string Mutate(std::string input, std::mt19937_64* random) {
  static constexpr std::array<std::string_view, 24> kTokens = {
      "BI",   " ID ", " EI", "/W ", "/H ",  "/CS /G ", "/CS /RGB ", "/BPC ",
      "1 ",   "8 ",   "4 ",  "/F ", "/Fl ", "/LZW ",   "/AHx ",     "/A85 ",
      "/RL ", "[",    "]",   "~>",  ">",    "\x80",    "q ",        "% c\n"};
  std::uniform_int_distribution<int> action(0, 4);
  const int count = 1 + static_cast<int>((*random)() % 4);
  for (int step = 0; step < count; ++step) {
    const std::size_t position =
        input.empty() ? 0 : (*random)() % (input.size() + 1);
    switch (action(*random)) {
      case 0:
        if (position < input.size()) {
          input[position] = static_cast<char>((*random)() & 0xff);
        }
        break;
      case 1:
        input.insert(position, 1, static_cast<char>((*random)() & 0xff));
        break;
      case 2:
        if (position < input.size()) {
          input.erase(position, 1 + ((*random)() % 8));
        }
        break;
      case 3:
        input.insert(position, kTokens[(*random)() % kTokens.size()]);
        break;
      default:
        if (position < input.size()) {
          input.erase(position);
        }
        break;
    }
  }
  if (input.size() > kMaxInputBytes) {
    input.resize(kMaxInputBytes);
  }
  return input;
}

bool IsNumber(std::string_view text) {
  return !text.empty() &&
         text.find_first_not_of("0123456789") == std::string_view::npos;
}

int Replay(int argc, char** argv) {
  for (int index = 1; index < argc; ++index) {
    std::ifstream file(argv[index], std::ios::binary);
    if (!file) {
      std::cerr << "cannot read " << argv[index] << "\n";
      return 1;
    }
    Run(std::string(std::istreambuf_iterator<char>(file), {}));
  }
  return 0;
}

int Fuzz(std::uint64_t iterations, std::uint64_t seed) {
  std::mt19937_64 random(seed);
  std::vector<std::string> pool = Seeds();
  for (const std::string& input : pool) {
    Run(input);
  }
  for (std::uint64_t iteration = 0; iteration < iterations; ++iteration) {
    std::string input = Mutate(pool[random() % pool.size()], &random);
    Run(input);
    // Keep some mutants so later mutations stack on earlier ones.
    if (iteration % 64 == 0 && pool.size() < 256) {
      pool.push_back(std::move(input));
    }
  }
  std::cout << "scan fuzz: " << iterations << " inputs, seed " << seed << "\n";
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  try {
    if (argc > 1 && !IsNumber(argv[1])) {
      return Replay(argc, argv);
    }
    return Fuzz(argc > 1 ? std::strtoull(argv[1], nullptr, 10) : 20000,
                argc > 2 ? std::strtoull(argv[2], nullptr, 10) : 0);
  } catch (const std::exception& error) {
    // An exception that escapes the target is a finding; fail like a crash.
    std::cerr << "uncaught exception: " << error.what() << "\n";
    std::abort();
  }
}
