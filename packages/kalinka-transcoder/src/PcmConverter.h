#pragma once

#include "AudioInfo.h"
#include "SignalPath.h"
#include "dsp/output/PlanarPcm.h"
#include "dsp/output/Quantiser.h"

#include <cstdint>
#include <memory>
#include <span>
#include <vector>

struct soxr;

/// PCM as an encoder takes it: interleaved, each sample in the top `bits` of a
/// 32-bit word.
struct PcmFormat {
  unsigned sampleRate;
  unsigned channels;
  unsigned bits;
};

/**
 * @brief Turns decoded PCM into the rate, channels and depth asked for.
 *
 * Integer samples that need no computing come out exactly as they went in;
 * anything else is rounded with TPDF dither. The dither is seeded alike in
 * every converter, so the same input always gives the same output.
 * @note Not thread-safe.
 */
class PcmConverter {
public:
  /**
   * @param source The PCM fed in; DSD is not taken.
   * @param gain Linear, applied before rounding.
   * @throws std::runtime_error for a conversion that cannot be made.
   */
  PcmConverter(const StreamAudioFormat &source, const PcmFormat &output,
               double gain = 1.0);
  ~PcmConverter();

  /// Appends to @p out what @p pcm, whole source frames, comes to so far.
  void process(std::span<const uint8_t> pcm, std::vector<int32_t> &out);
  /// Appends what the resampler still holds. Nothing may follow it.
  void finish(std::vector<int32_t> &out);
  /// The output frames @p sourceFrames come to.
  uint64_t framesFor(uint64_t sourceFrames) const;
  /// What is done to the samples, in order; nothing when they stay as they are.
  std::vector<SignalStep> describe() const;

private:
  struct Resampler;

  const StreamAudioFormat source;
  const PcmFormat output;
  const double gain;
  const bool exact;
  std::unique_ptr<Resampler> resampler;
  PlanarScratch planar;
  Quantiser quantiser;

  void mix(size_t frames);
  void pack(const double *const *planes, size_t frames,
            std::vector<int32_t> &out);
};
