#pragma once

#include "AudioInfo.h"
#include "dsp/output/Spectrum.h"

#include <array>
#include <memory>
#include <optional>
#include <span>

/// Direct analysis of chronological DSD bits, including those carried in DoP.
/// Only construction and enabling spectrum allocate on the reporting thread.
class DsdMeterAnalyzer {
public:
  static bool supports(const StreamAudioFormat &format);
  DsdMeterAnalyzer(const StreamAudioFormat &format, bool spectrum);
  ~DsdMeterAnalyzer();

  /// Change the spectrum subscription without disturbing channel RMS.
  void enableSpectrum(bool enabled);
  /// Clears the histories after a discontinuity.
  void reset();
  /// One 10 ms window of transport frames in device byte order.
  void feed(std::span<const uint8_t> packed);
  /// Audio-band RMS per channel, relative to full modulation.
  std::array<float, 2> rms();
  /// Spectrum of the channel mean over the last 85–93 ms.
  std::optional<SpectrumBands> spectrum();

private:
  struct Impl;
  std::unique_ptr<Impl> impl;
};
