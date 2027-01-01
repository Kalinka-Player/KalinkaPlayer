#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <span>
#include <vector>

/// Each third-octave band's level, in half-dB steps below full scale.
using SpectrumBands = std::array<uint8_t, 31>;

/// Maps one-sided Hann FFT bin powers to the meter's third-octave scale.
class SpectrumScale {
public:
  void reset(unsigned rate, size_t size);
  SpectrumBands encode(std::span<const double> power, double fullScale) const;
  /// Read only the bins inside the bands from a packed real FFT.
  SpectrumBands encodeFft(std::span<const double> fft, double fullScale) const;

private:
  struct Band {
    /// Bins [first, end) summed; first == end above half the rate.
    size_t first = 0;
    size_t end = 0;
  };

  std::array<Band, std::tuple_size_v<SpectrumBands>> bands{};
};

/**
 * @brief The spectrum of a mono signal in the 31 third-octave bands from
 * 20 Hz to 20 kHz (centres 1 kHz × 2^(n/3), n from −17 to 13), over the newest
 * 4096 samples fed to it up to 48 kHz, 8192 up to 96 kHz and 16384 above:
 * about 85 ms, in bins about 12 Hz apart.
 *
 * A band reads 0 for a full-scale sine inside it, one more per half dB below,
 * and 255 at −127.5 dB or under, or above half the rate. A band narrower than
 * the bins between which it falls reads the nearest of them.
 *
 * @note Allocates only when constructed: reset(), feed() and analyse() may run
 * on the audio thread.
 */
class SpectrumAnalyzer {
public:
  static constexpr size_t kBands = std::tuple_size_v<SpectrumBands>;

  SpectrumAnalyzer();
  ~SpectrumAnalyzer();
  SpectrumAnalyzer(const SpectrumAnalyzer &) = delete;
  SpectrumAnalyzer &operator=(const SpectrumAnalyzer &) = delete;

  /// Starts over at @p rate, with silence before what is fed next.
  void reset(unsigned rate);
  /// Feeds the mean of @p left and @p right, scaled by @p gain.
  void feed(const double *left, const double *right, size_t frames,
            double gain);
  SpectrumBands analyse();

private:
  struct Transform;
  /// One for each size, smallest first.
  std::array<std::unique_ptr<Transform>, 3> transforms;
  /// Which of them suits the rate.
  size_t active = 0;
  /// The newest samples, a ring of the largest size.
  std::vector<double> history;
  size_t head = 0;
  SpectrumScale scale;
};
