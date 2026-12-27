#pragma once

#include "PcmConverter.h"
#include "TranscodeRequest.h"

#include <cstdint>
#include <memory>
#include <optional>
#include <span>
#include <vector>

/**
 * @brief Encodes one stream, front to back, without ever going back over what
 * it has put out.
 * @note Not thread-safe.
 */
class AudioEncoder {
public:
  virtual ~AudioEncoder() = default;
  /// Appends to @p out what @p samples, whole frames, come to so far; the
  /// first call also puts out the header.
  virtual void encode(std::span<const int32_t> samples,
                      std::vector<uint8_t> &out) = 0;
  /// Appends the rest. Nothing may follow it.
  virtual void finish(std::vector<uint8_t> &out) = 0;
};

/**
 * @param frames The stream's length, if known.
 * @throws std::runtime_error for a format @p codec cannot carry.
 */
std::unique_ptr<AudioEncoder> makeEncoder(OutputCodec codec,
                                          const PcmFormat &format,
                                          std::optional<uint64_t> frames,
                                          uint64_t epoch = 0,
                                          uint64_t origin = 0);
