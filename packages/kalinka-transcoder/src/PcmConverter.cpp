#include "PcmConverter.h"

#include "dsp/dsd/DsdPcmRate.h"

#include <soxr.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <stdexcept>
#include <string>

namespace {
constexpr const char *kResample = "resample";
constexpr uint64_t kDitherSeed = 0x6b616c696e6b61;

// Index SplitMix64 by sample so seeks and partial blocks draw the same TPDF.
double triangular(uint64_t index) {
  uint64_t z = kDitherSeed + index * 0x9e3779b97f4a7c15ull;
  z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ull;
  z = (z ^ (z >> 27)) * 0x94d049bb133111ebull;
  z ^= z >> 31;
  return (double(uint32_t(z)) - double(z >> 32)) * 0x1p-32;
}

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
                           const PcmFormat &output, double gain,
                           uint64_t origin)
    : source(source), output(output), gain(gain),
      exact(gain == 1.0 && source.sampleRate == output.sampleRate &&
            !isFloat(source.sampleFormat)),
      position(origin) {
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
  if (pcm.empty())
    return;
  if (pcm.size() % frameBytes)
    throw std::invalid_argument("Incomplete PCM frame");
  if (exact && source.channels == output.channels &&
      sampleBits(source.sampleFormat) <= output.bits) {
    const auto frames = pcm.size() / frameBytes;
    const auto count = frames * output.channels;
    const auto at = out.size();
    out.resize(at + count);
    convertSampleFormat(pcm.data(), source.sampleFormat, count,
                        out.data() + at, PCM32_LE, count * sizeof(int32_t));
    position += frames;
    return;
  }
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

void PcmConverter::finish(std::vector<int32_t> &out,
                          std::optional<uint64_t> end) {
  if (!resampler)
    return;
  const auto emit = [&](const double *const *planes, size_t made) {
    if (end)
      made = std::min<uint64_t>(made, *end - position);
    pack(planes, made, out);
  };
  if (end && position > *end)
    throw std::runtime_error("Resampler passed the end of the run");
  // A phase reset can put a half-frame tie on the other side of a binary ulp.
  if (end && position < *end) {
    for (size_t left = 1 + source.sampleRate / output.sampleRate; left;) {
      const auto count = std::min(left, kPlanarFrames);
      for (unsigned c = 0; c < output.channels; ++c)
        std::fill_n(planar.planes()[c], count, 0.0);
      resampler->run(planar.planes(), output.channels, count, emit);
      left -= count;
    }
  }
  resampler->run(nullptr, output.channels, 0, emit);
  if (end && position != *end)
    throw std::runtime_error("Resampler ended before the run");
}

uint64_t PcmConverter::framesFor(uint64_t sourceFrames) const {
  return framesFor(sourceFrames, source.sampleRate, output.sampleRate);
}

uint64_t PcmConverter::framesFor(uint64_t frames, unsigned from, unsigned to) {
  if (from == to)
    return frames;
  if (!from || !to)
    throw std::invalid_argument("Invalid PCM rate");
  const auto product = static_cast<__uint128_t>(frames) * to;
  // At a half frame match soxr's binary ratio, including downward ties.
  if (product % from * 2 == from && frames <= (1ull << 52) &&
      product / from < (1ull << 52))
    return uint64_t(double(frames) / (double(from) / to) + 0.5);
  const auto rounded = (product + from / 2) / from;
  if (rounded > UINT64_MAX)
    throw std::overflow_error("Output length out of range");
  return uint64_t(rounded);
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
  const double scale = double(1ull << (output.bits - 1));
  for (size_t i = 0; i < frames; ++i, ++position)
    for (unsigned c = 0; c < output.channels; ++c) {
      double sample = planes[c][i] * gain * scale;
      if (!std::isfinite(sample))
        throw std::runtime_error("Non-finite audio sample");
      if (!exact || sample != std::trunc(sample))
        sample += triangular(position * output.channels + c);
      const auto rounded =
          std::clamp(std::nearbyint(sample), -scale, scale - 1);
      out[at + i * output.channels + c] =
          int32_t(uint32_t(int32_t(rounded)) << (32 - output.bits));
    }
}
