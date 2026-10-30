// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#include "nvert_native/memory.h"

#include <atomic>
#include <bit>
#include <cstddef>

#ifdef __APPLE__
#include <mach/kern_return.h>
#include <mach/mach_init.h>
#include <mach/vm_types.h>
#include <malloc/malloc.h>
#endif

// AddressSanitizer replaces the malloc zones, so the budget stays off there.
#ifdef __has_feature
#if __has_feature(address_sanitizer)
#define NVERT_NATIVE_SANITIZED_MALLOC 1
#endif
#endif

namespace nvert_native {
namespace {

std::atomic<std::size_t> used_bytes{0};
std::atomic<std::size_t> budget_bytes{0};

#if defined(__APPLE__) && !defined(NVERT_NATIVE_SANITIZED_MALLOC)

// Counts bytes against the budget, or fails without counting them.
bool Reserve(std::size_t size) {
  std::size_t current = used_bytes.load(std::memory_order_relaxed);
  while (true) {
    const std::size_t limit = budget_bytes.load(std::memory_order_relaxed);
    if (limit != 0 && (size > limit || current > limit - size)) return false;
    if (used_bytes.compare_exchange_weak(current, current + size,
                                         std::memory_order_relaxed)) {
      return true;
    }
  }
}

// Releases counted bytes. Memory allocated before the budget was set is not
// counted, so the count stops at zero instead of wrapping.
void Release(std::size_t size) {
  std::size_t current = used_bytes.load(std::memory_order_relaxed);
  while (!used_bytes.compare_exchange_weak(current,
                                           current > size ? current - size : 0,
                                           std::memory_order_relaxed)) {
  }
}

// The zone that held malloc's allocations before the budget zone took over.
malloc_zone_t* base_zone = nullptr;
malloc_zone_t budget_zone;

// Corrects the count from the requested to the size the base zone reserved.
void* Counted(void* pointer, std::size_t counted) {
  if (pointer == nullptr) {
    Release(counted);
    return nullptr;
  }
  const std::size_t actual = base_zone->size(base_zone, pointer);
  if (actual > counted) {
    used_bytes.fetch_add(actual - counted, std::memory_order_relaxed);
  } else {
    Release(counted - actual);
  }
  return pointer;
}

std::size_t ZoneSize(malloc_zone_t* /*zone*/, const void* pointer) {
  return base_zone->size(base_zone, pointer);
}

void* ZoneMalloc(malloc_zone_t* /*zone*/, std::size_t size) {
  if (!Reserve(size)) return nullptr;
  return Counted(base_zone->malloc(base_zone, size), size);
}

void* ZoneCalloc(malloc_zone_t* /*zone*/, std::size_t count, std::size_t size) {
  std::size_t total = 0;
  if (__builtin_mul_overflow(count, size, &total) || !Reserve(total)) {
    return nullptr;
  }
  return Counted(base_zone->calloc(base_zone, count, size), total);
}

void* ZoneValloc(malloc_zone_t* /*zone*/, std::size_t size) {
  if (!Reserve(size)) return nullptr;
  return Counted(base_zone->valloc(base_zone, size), size);
}

void ZoneFree(malloc_zone_t* /*zone*/, void* pointer) {
  if (pointer == nullptr) return;
  Release(base_zone->size(base_zone, pointer));
  base_zone->free(base_zone, pointer);
}

void* ZoneRealloc(malloc_zone_t* zone, void* pointer, std::size_t size) {
  if (pointer == nullptr) return ZoneMalloc(zone, size);
  const std::size_t old_size = base_zone->size(base_zone, pointer);
  const std::size_t growth = size > old_size ? size - old_size : 0;
  if (!Reserve(growth)) return nullptr;
  void* result = base_zone->realloc(base_zone, pointer, size);
  if (result == nullptr) {
    Release(growth);
    return nullptr;
  }
  return Counted(result, old_size + growth) == nullptr ? nullptr : result;
}

void ZoneDestroy(malloc_zone_t* /*zone*/) {}

unsigned ZoneBatchMalloc(malloc_zone_t* zone, std::size_t size, void** results,
                         unsigned count) {
  unsigned allocated = 0;
  while (allocated < count) {
    void* pointer = ZoneMalloc(zone, size);
    if (pointer == nullptr) break;
    results[allocated++] = pointer;
  }
  return allocated;
}

void ZoneBatchFree(malloc_zone_t* zone, void** pointers, unsigned count) {
  for (unsigned index = 0; index < count; ++index) {
    ZoneFree(zone, pointers[index]);
  }
}

void* ZoneMemalign(malloc_zone_t* /*zone*/, std::size_t alignment,
                   std::size_t size) {
  if (!Reserve(size)) return nullptr;
  return Counted(base_zone->memalign(base_zone, alignment, size), size);
}

void ZoneFreeDefiniteSize(malloc_zone_t* zone, void* pointer,
                          std::size_t /*size*/) {
  ZoneFree(zone, pointer);
}

std::size_t ZonePressureRelief(malloc_zone_t* /*zone*/, std::size_t goal) {
  return base_zone->pressure_relief(base_zone, goal);
}

// Puts the budget zone first, where malloc and free look, by the zone order
// rule that jemalloc also relies on: unregistering moves the last zone into
// the freed slot, and registering appends.
bool InstallZone() {
  vm_address_t* zones = nullptr;
  unsigned count = 0;
  if (malloc_get_all_zones(mach_task_self(), nullptr, &zones, &count) !=
          KERN_SUCCESS ||
      count == 0) {
    return false;
  }
  base_zone = std::bit_cast<malloc_zone_t*>(zones[0]);
  budget_zone = malloc_zone_t{};
  budget_zone.size = ZoneSize;
  budget_zone.malloc = ZoneMalloc;
  budget_zone.calloc = ZoneCalloc;
  budget_zone.valloc = ZoneValloc;
  budget_zone.free = ZoneFree;
  budget_zone.realloc = ZoneRealloc;
  budget_zone.destroy = ZoneDestroy;
  budget_zone.zone_name = "nvert_native_budget";
  budget_zone.batch_malloc = ZoneBatchMalloc;
  budget_zone.batch_free = ZoneBatchFree;
  budget_zone.introspect = base_zone->introspect;
  // Version 9 has memalign, free_definite_size, and pressure_relief; free()
  // then finds a pointer's zone through size(), which the base zone answers.
  budget_zone.version = 9;
  budget_zone.memalign = ZoneMemalign;
  budget_zone.free_definite_size = ZoneFreeDefiniteSize;
  budget_zone.pressure_relief = ZonePressureRelief;
  malloc_zone_register(&budget_zone);
  malloc_zone_unregister(base_zone);
  malloc_zone_register(base_zone);
  return true;
}

bool EnsureZone() {
  static const bool kInstalled = InstallZone();
  return kInstalled;
}

#else

bool EnsureZone() { return false; }

#endif

}  // namespace

bool SetAllocationBudget(std::size_t bytes) {
  if (!EnsureZone()) return false;
  budget_bytes.store(bytes, std::memory_order_relaxed);
  return true;
}

std::size_t AllocatedBytes() {
  return used_bytes.load(std::memory_order_relaxed);
}

}  // namespace nvert_native
