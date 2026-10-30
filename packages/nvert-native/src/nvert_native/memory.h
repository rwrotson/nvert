// Copyright 2026 Igor Lashkov
// SPDX-License-Identifier: MIT

#ifndef NVERT_NATIVE_MEMORY_H_
#define NVERT_NATIVE_MEMORY_H_

#include <cstddef>

namespace nvert_native {

// Limits the bytes that malloc, and so operator new in this process and in
// libqpdf and Little CMS, may hold after the call; an allocation beyond the
// budget fails as out of memory. A budget of 0 removes the limit. Returns
// false where the platform has no accounted allocator (only macOS has one;
// Linux and Windows workers use RLIMIT_AS and job objects instead) or a
// sanitizer owns malloc.
bool SetAllocationBudget(std::size_t bytes);

// Returns the bytes counted against the budget since it was first set.
std::size_t AllocatedBytes();

}  // namespace nvert_native

#endif  // NVERT_NATIVE_MEMORY_H_
