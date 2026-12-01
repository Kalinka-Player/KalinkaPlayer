#pragma once

#include <array>
#include <cstddef>
#include <filesystem>
#include <string_view>
#include <vector>

/// Coefficients from REW's filter impulse WAV, at their original gain and rate.
/// Mono uses the first channel for both speakers.
struct FirImpulse {
  unsigned rate;
  std::array<std::vector<double>, 2> channels;
  /// Maximum imported frames per channel supported by this renderer.
  static size_t deviceTapLimit(
      const std::filesystem::path &compatible = "/proc/device-tree/compatible");
  static unsigned sampleRate(const std::filesystem::path &path);
  static FirImpulse decode(std::string_view wav,
                           size_t deviceLimit = deviceTapLimit());
  static FirImpulse load(const std::filesystem::path &path,
                         size_t deviceLimit = deviceTapLimit());
};
