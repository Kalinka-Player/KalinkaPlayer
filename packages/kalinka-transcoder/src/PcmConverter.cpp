#include "PcmConverter.h"

#include "dsp/dsd/DsdPcmRate.h"

#include <soxr.h>

#include <algorithm>
#include <array>
#include <stdexcept>
#include <string>

namespace {
constexpr const char *kResample = "resample";
constexpr uint64_t kDitherSeed = 0x6b616c696e6b61;

void check(soxr_error_t error) {
  if (error)
    throw std::runtime_error(std::string("Resampling failed: ") + error);
}
} // namespace

struct PcmConverter::Resampler {
  std::unique_ptr<soxr, decltype(&soxr_delete)> engine{nullptr, soxr_delete};
  PlanarScratch resampled;

  Resampler(unsigned from, unsigned to, unsigned channels) {
    const auto io = soxr_io_spec(SOXR_FLOAT64_S, SOXR_FLOAT64_S);
    const auto quality = soxr_quality_spec(SOXR_VHQ, 0);
    const auto runtime = soxr_runtime_spec(1);
    soxr_error_t error = nullptr;
    engine.reset(
        soxr_create(from, to, channels, &error, &io, &quality, &runtime));
    check(error);
  }

  /// Feeds @p frames of @p planes, null for the end, and hands every block
  /// that comes out to @p take.
  template <typename Take>
  void run(double *const *planes, unsigned channels, size_t frames,
           Take &&take) {
    std::array<const double *, kPlanarChannels> in{};
    if (planes)
      std::copy_n(planes, channels, in.begin());
    for (;;) {
      size_t used = 0, made = 0;
      check(soxr_process(engine.get(), planes ? in.data() : nullptr, frames,
                         &used, const_cast<double **>(resampled.planes()),
                         kPlanarFrames, &made));
      if (made)
        take(resampled.planes(), made);
      for (unsigned c = 0; planes && c < channels; ++c)
        in[c] += used;
      frames -= used;
      if (!frames && made < kPlanarFrames)
        return;
    }
  }
};

PcmConverter::PcmConverter(const StreamAudioFormat &source,
                           const PcmFormat &output, double gain)
    : source(source), output(output), gain(gain),
      exact(gain == 1.0 && source.sampleRate == output.sampleRate &&
            !isFloat(source.sampleFormat)),
      quantiser(kPlanarFrames, kPlanarChannels, kDitherSeed) {
  if (source.channels > kPlanarChannels || output.channels > kPlanarChannels)
    throw std::runtime_error("Too many channels");
  if (source.channels != output.channels && output.channels != 1 &&
      source.channels != 1)
    throw std::runtime_error("Unsupported channel conversion");
  if (source.sampleRate != output.sampleRate)
    resampler = std::make_unique<Resampler>(source.sampleRate,
                                            output.sampleRate, output.channels);
}

PcmConverter::~PcmConverter() = default;

void PcmConverter::process(std::span<const uint8_t> pcm,
                           std::vector<int32_t> &out) {
  const size_t frameBytes = sampleSize(source.sampleFormat) * source.channels;
  for (size_t left = pcm.size() / frameBytes; left;) {
    const auto frames = std::min(left, kPlanarFrames);
    readPlanar(pcm.data(), source.sampleFormat, source.channels, frames,
               planar.planes());
    mix(frames);
    if (resampler)
      resampler->run(planar.planes(), output.channels, frames,
                     [&](const double *const *planes, size_t made) {
                       pack(planes, made, out);
                     });
    else
      pack(planar.planes(), frames, out);
    pcm = pcm.subspan(frames * frameBytes);
    left -= frames;
  }
}

void PcmConverter::finish(std::vector<int32_t> &out) {
  if (resampler)
    resampler->run(nullptr, output.channels, 0,
                   [&](const double *const *planes, size_t made) {
                     pack(planes, made, out);
                   });
}

uint64_t PcmConverter::framesFor(uint64_t sourceFrames) const {
  if (!resampler)
    return sourceFrames;
  // As soxr computes it: in integers, a tie can round the other way.
  const double ratio = double(source.sampleRate) / output.sampleRate;
  return uint64_t(double(sourceFrames) / ratio + 0.5);
}

std::vector<SignalStep> PcmConverter::describe() const {
  std::vector<SignalStep> steps;
  const unsigned sourceBits = source.bitsPerSample
                                  ? source.bitsPerSample
                                  : unsigned(sampleBits(source.sampleFormat));
  const bool mixesDown = source.channels > output.channels;
  const bool computes = !exact || mixesDown || output.bits < sourceBits;

  if (source.channels < output.channels)
    steps.push_back(signal_step::monoOnBoth());
  if (computes && !isFloat(source.sampleFormat))
    steps.push_back(signal_step::toFloat(source));
  if (mixesDown)
    steps.push_back({signal_step::kChannels, "Mixed to mono",
                     "The average of left and right"});
  if (resampler)
    steps.push_back({kResample, "Resampling",
                     pcmRateText(source.sampleRate) + " to " +
                         pcmRateText(output.sampleRate)});
  if (gain != 1.0)
    steps.push_back(signal_step::dsdGain(gain));
  if (computes) {
    const auto rounded = signal_step::toInteger(output.bits, output.bits);
    steps.insert(steps.end(), rounded.begin(), rounded.end());
  } else if (output.bits > sourceBits) {
    steps.push_back(signal_step::zeroPadding(sourceBits, output.bits));
  }
  return steps;
}

void PcmConverter::mix(size_t frames) {
  if (source.channels == output.channels)
    return;
  auto *const *planes = planar.planes();
  if (source.channels == 1) {
    for (unsigned c = 1; c < output.channels; ++c)
      std::copy_n(planes[0], frames, planes[c]);
    return;
  }
  for (size_t i = 0; i < frames; ++i) {
    double sum = 0;
    for (unsigned c = 0; c < source.channels; ++c)
      sum += planes[c][i];
    planes[0][i] = sum / source.channels;
  }
}

void PcmConverter::pack(const double *const *planes, size_t frames,
                        std::vector<int32_t> &out) {
  const auto at = out.size();
  out.resize(at + frames * output.channels);
  quantiser.pack(planes, output.channels, frames, {gain, gain, frames},
                 PCM32_LE, output.bits, out.data() + at, exact);
}
