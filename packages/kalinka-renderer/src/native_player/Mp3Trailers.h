#pragma once

#include <cstddef>
#include <cstdint>
#include <functional>
#include <optional>
#include <span>

namespace mp3 {
using ReadAt = std::function<bool(uint64_t, std::span<uint8_t>)>;
using FrameEnd = size_t(std::span<const uint8_t>, bool atAudioStart);

/**
 * @brief Exclusive end of the MPEG data for indexing and playback.
 * @param prefix First ten bytes, or the entire file if shorter.
 * @param readAt Fills the window or returns false if the source cannot seek.
 * @param frameEnd End of the last complete frame sequence in a window, or zero.
 * @return No value if the initial seek fails. Later read failures propagate.
 */
std::optional<uint64_t> audioEnd(uint64_t fileSize,
                                 std::span<const uint8_t> prefix,
                                 const ReadAt &readAt, FrameEnd &frameEnd);
} // namespace mp3
