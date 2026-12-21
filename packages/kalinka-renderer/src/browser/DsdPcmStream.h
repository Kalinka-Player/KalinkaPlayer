#pragma once

#include "DsdContainer.h"
#include "dsp/dsd/DsdToPcm.h"

#include <cstddef>
#include <cstdint>
#include <memory>
#include <span>
#include <string>
#include <vector>

/**
 * @brief A DSD file converted to PCM by the renderer's own reader and
 * converter, for a renderer that fetches the file itself, such as a browser.
 *
 * It does no I/O: the caller hands over the file's bytes from where seek()
 * says, and takes the PCM out as it is ready. The PCM is the converter's
 * float64 at the chosen rate. The browser defaults to twice the DSD family's
 * base rate and the automatic filter. Frame 0 is the first sample. Output is
 * exactly frames() long: the converter's lag is dropped at the start and its
 * tail brought out after the last byte. A seek gives the same samples as
 * converting from the start.
 * @note Not thread-safe.
 */
class DsdPcmStream {
public:
  /**
   * @brief Reads the header from @p head, the file's first bytes.
   * @return Null when @p head stops short of the audio.
   * @throws std::runtime_error, its message for the listener, for a file it
   * cannot play.
   */
  static std::unique_ptr<DsdPcmStream> open(std::span<const uint8_t> head,
       const std::string &rate = "auto", const std::string &filter = "auto");

  unsigned channels() const { return channels_; }
  unsigned dsdRate() const { return dsdRate_; }
  unsigned pcmRate() const { return pcmRate_; }
  /// The PCM frames the whole file converts to.
  uint64_t frames() const { return frames_; }
  /// The frame the next take() starts at.
  uint64_t position() const { return taken; }

  /**
   * @brief Starts again at PCM frame @p frame, at most frames().
   * @return The offset in the file the next bytes handed to feed() must
   * start at.
   */
  uint64_t seek(uint64_t frame);

  /// Hands over the file's next bytes, from where seek() said on. Bytes past
  /// the audio are ignored.
  void feed(std::span<const uint8_t> bytes);
  /// Whether every byte of the audio has been handed over.
  bool fed() const { return done; }
  /// Frames ready to take; after the last byte, every one still to come.
  size_t ready() const { return pending.empty() ? 0 : pending[0].size(); }

  /**
   * @brief Moves up to @p count ready frames into @p out, one array per
   * channel.
   * @return The frames moved.
   */
  size_t take(double *const *out, size_t count);

private:
  DsdPcmStream();

  DsdContainer container;
  std::unique_ptr<DsdToPcm> converter;
  unsigned channels_ = 0, dsdRate_ = 0, pcmRate_ = 0;
  uint64_t frames_ = 0, audioStart = 0;
  /// Frames the converter has made since the last seek, kept or not.
  uint64_t made = 0;
  /// Where the frames made since the last seek start, before the target.
  uint64_t first = 0;
  /// The frame the next one kept is, and the frame take() hands out next.
  uint64_t kept = 0, taken = 0;
  bool done = false;
  /// Bytes handed over that do not yet make a whole block.
  std::vector<uint8_t> carry;
  std::vector<std::vector<double>> planes, pending;
  std::vector<double *> targets;

  /// Converts @p bytes of each channel, interleaved, keeping what falls in
  /// the stream from the target on.
  void convert(const uint8_t *in, size_t bytes);
};
