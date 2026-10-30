// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/memory.h"

#include <array>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <memory>
#include <new>
#include <string_view>
#include <vector>

#include <gtest/gtest.h>

#ifdef __APPLE__
#include <mach/kern_return.h>
#include <mach/mach_init.h>
#include <mach/vm_types.h>
#include <malloc/malloc.h>

#include <bit>
#endif

namespace nvert_native {
namespace {

constexpr std::size_t kMegabyte = std::size_t{1024} * 1024;

// Frees a malloc allocation when a test ends, including after a failed
// assertion.
using Allocation = std::unique_ptr<void, decltype(&std::free)>;

Allocation Allocate(std::size_t size) {
  return {std::malloc(size), &std::free};
}

// Removes the budget when a test ends, so later tests allocate freely.
class BudgetTest : public ::testing::Test {
 protected:
  void SetUp() override {
    if (!SetAllocationBudget(0)) {
      GTEST_SKIP() << "no accounted allocator on this platform or build";
    }
  }
  void TearDown() override { SetAllocationBudget(0); }

  // Leaves room for this many more bytes.
  static void Allow(std::size_t bytes) {
    ASSERT_TRUE(SetAllocationBudget(AllocatedBytes() + bytes));
  }
};

TEST_F(BudgetTest, RejectsAllocationsBeyondTheBudget) {
  Allow(kMegabyte);
  const Allocation small = Allocate(1024);
  ASSERT_NE(small, nullptr);
  EXPECT_EQ(Allocate(8 * kMegabyte), nullptr);
  EXPECT_THROW(std::vector<char>(8 * kMegabyte), std::bad_alloc);

  ASSERT_TRUE(SetAllocationBudget(0));
  EXPECT_NE(Allocate(8 * kMegabyte), nullptr);
}

TEST_F(BudgetTest, CountsAndReleasesBytes) {
  const std::size_t before = AllocatedBytes();
  Allocation allocation = Allocate(4 * kMegabyte);
  ASSERT_NE(allocation, nullptr);
  EXPECT_GE(AllocatedBytes(), before + (4 * kMegabyte));
  allocation.reset();
  EXPECT_LT(AllocatedBytes(), before + kMegabyte);
}

#ifdef __APPLE__

malloc_zone_t* BudgetZone() {
  vm_address_t* zones = nullptr;
  unsigned count = 0;
  if (malloc_get_all_zones(mach_task_self(), nullptr, &zones, &count) !=
      KERN_SUCCESS) {
    return nullptr;
  }
  for (unsigned index = 0; index < count; ++index) {
    auto* zone = std::bit_cast<malloc_zone_t*>(zones[index]);
    if (zone->zone_name != nullptr &&
        std::string_view(zone->zone_name) == "nvert_native_budget") {
      return zone;
    }
  }
  return nullptr;
}

TEST_F(BudgetTest, EveryZoneFunctionHonorsTheBudget) {
  malloc_zone_t* zone = BudgetZone();
  ASSERT_NE(zone, nullptr);
  Allow(2 * kMegabyte);

  void* cleared = zone->calloc(zone, 16, 16);
  ASSERT_NE(cleared, nullptr);
  EXPECT_EQ(static_cast<unsigned char*>(cleared)[255], 0);
  EXPECT_GE(zone->size(zone, cleared), 256U);
  EXPECT_EQ(zone->calloc(zone, std::numeric_limits<std::size_t>::max(), 2),
            nullptr);
  EXPECT_EQ(zone->calloc(zone, kMegabyte, 8), nullptr);

  void* page = zone->valloc(zone, 4096);
  ASSERT_NE(page, nullptr);
  EXPECT_EQ(std::bit_cast<std::uintptr_t>(page) % 4096, 0U);
  EXPECT_EQ(zone->valloc(zone, 8 * kMegabyte), nullptr);

  void* aligned = zone->memalign(zone, 64, 100);
  ASSERT_NE(aligned, nullptr);
  EXPECT_EQ(std::bit_cast<std::uintptr_t>(aligned) % 64, 0U);
  EXPECT_EQ(zone->memalign(zone, 64, 8 * kMegabyte), nullptr);

  void* grown = zone->realloc(zone, nullptr, 32);
  ASSERT_NE(grown, nullptr);
  std::memset(grown, 7, 32);
  grown = zone->realloc(zone, grown, 4096);
  ASSERT_NE(grown, nullptr);
  EXPECT_EQ(static_cast<unsigned char*>(grown)[31], 7);
  grown = zone->realloc(zone, grown, 16);
  ASSERT_NE(grown, nullptr);
  EXPECT_EQ(zone->realloc(zone, grown, 8 * kMegabyte), nullptr);

  std::array<void*, 4> batch{};
  EXPECT_EQ(zone->batch_malloc(zone, 64, batch.data(), 4), 4U);
  zone->batch_free(zone, batch.data(), 4);
  Allow(3 * kMegabyte / 2);
  EXPECT_EQ(zone->batch_malloc(zone, kMegabyte, batch.data(), 4), 1U);
  zone->batch_free(zone, batch.data(), 1);

  zone->free_definite_size(zone, aligned, 100);
  zone->free(zone, nullptr);
  zone->free(zone, page);
  zone->free(zone, cleared);
  zone->free(zone, grown);
  EXPECT_GE(zone->pressure_relief(zone, 0), 0U);
  zone->destroy(zone);
}

#endif

}  // namespace
}  // namespace nvert_native
