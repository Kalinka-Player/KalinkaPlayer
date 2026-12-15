#pragma once

#include <cstdint>
#include <span>
#include <vector>

/**
 * @brief Fragmented MP4 of FLAC frames that keep their samples verbatim: PCM
 * in a form every browser's Media Source Extensions take, with no encoder.
 *
 * Samples are 24-bit in blocks of kBlock frames, only the track's last block
 * shorter. Each media segment's frames are numbered from where it starts, so
 * one made after a seek stands alone.
 */
class FlacFragments {
public:
  static constexpr unsigned kBlock = 4096;

  /**
   * @param rate Frames a second, below 2^20.
   * @param channels 1 to 8.
   * @param frames The whole track's length.
   * @throws std::invalid_argument for a rate or channel count FLAC cannot
   * carry.
   */
  FlacFragments(unsigned rate, unsigned channels, uint64_t frames);

  /// The initialization segment: `ftyp` and a `moov` announcing fragments.
  std::vector<uint8_t> initialization() const;

  /**
   * @brief A `moof` and `mdat` carrying @p samples, interleaved 24-bit
   * values, as FLAC frames of kBlock frames.
   * @param first The track frame the samples start at: a multiple of kBlock.
   * @throws std::invalid_argument when @p first is not, or when the samples
   * end on a short block anywhere but at the track's end.
   */
  std::vector<uint8_t> segment(uint64_t first,
                               std::span<const int32_t> samples) const;

private:
  unsigned rate, channels;
  uint64_t frames;

  /// One verbatim FLAC frame of @p count frames from @p samples.
  void flacFrame(uint64_t number, const int32_t *samples, unsigned count,
                 std::vector<uint8_t> &out) const;
};
