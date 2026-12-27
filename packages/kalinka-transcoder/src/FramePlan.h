#pragma once

#include <algorithm>
#include <cstdint>
#include <numeric>
#include <stdexcept>

/// @brief Checked positive frame scaling, rounded towards the start.
inline uint64_t scaleFrames(uint64_t value, uint64_t to, uint64_t from) {
  if (!to || !from)
    throw std::invalid_argument("Invalid sample rate");
  const auto frames = static_cast<__uint128_t>(value) * to / from;
  if (frames > UINT64_MAX)
    throw std::overflow_error("Frame position out of range");
  return uint64_t(frames);
}

/// @brief An exact phase reset before the requested presentation frame.
struct FramePlan {
  uint64_t input;
  uint64_t output;
  uint64_t discard;

  static FramePlan seek(uint64_t target, unsigned from, unsigned to,
                        uint64_t history) {
    const auto frame = scaleFrames(target, from, to);
    const auto divisor = std::gcd(from, to);
    const auto p = from / divisor, q = to / divisor;
    const auto k = (frame - std::min(frame, history)) / p;
    return {k * p, k * q, target - k * q};
  }
};
