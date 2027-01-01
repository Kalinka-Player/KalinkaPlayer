#include "dsp/output/Spectrum.h"

#include <pffft_double.h>

#include <algorithm>
#include <cmath>
#include <new>
#include <numbers>

namespace {
constexpr size_t kSmallest = 4096;
/// The highest rate kSmallest serves: ~85 ms there. Each size up doubles both.
constexpr unsigned kSmallestUpTo = 48000;
/// n of the lowest band, centred on 1 kHz × 2^(n/3).
constexpr int kLowestBand = -17;

struct AlignedFree {
  void operator()(double *p) const { pffftd_aligned_free(p); }
};
using Aligned = std::unique_ptr<double[], AlignedFree>;

Aligned aligned(size_t n) {
  Aligned buffer(
      static_cast<double *>(pffftd_aligned_malloc(n * sizeof(double))));
  if (!buffer)
    throw std::bad_alloc();
  return buffer;
}
} // namespace

struct SpectrumAnalyzer::Transform {
  size_t size;
  std::unique_ptr<PFFFTD_Setup, decltype(&pffftd_destroy_setup)> setup;
  Aligned window, bins, work;
  /// What a full-scale sine sums to over the bins it falls in, Hann windowed.
  double fullScale;

  explicit Transform(size_t size)
      : size(size),
        setup(pffftd_new_setup(int(size), PFFFT_REAL), pffftd_destroy_setup),
        window(aligned(size)), bins(aligned(size)), work(aligned(size)),
        fullScale(double(size) * double(size) * 3 / 32) {
    if (!setup)
      throw std::bad_alloc();
    for (size_t i = 0; i < size; ++i)
      window[i] =
          0.5 - 0.5 * std::cos(2 * std::numbers::pi * double(i) / double(size));
  }
};

SpectrumAnalyzer::SpectrumAnalyzer() {
  for (size_t i = 0; i < transforms.size(); ++i)
    transforms[i] = std::make_unique<Transform>(kSmallest << i);
  history.resize(transforms.back()->size);
  reset(kSmallestUpTo);
}

SpectrumAnalyzer::~SpectrumAnalyzer() = default;

void SpectrumAnalyzer::reset(unsigned rate) {
  size_t i = 0;
  while (i + 1 < transforms.size() && rate > (kSmallestUpTo << i))
    ++i;
  active = i;
  std::ranges::fill(history, 0.);
  head = 0;
  const size_t size = transforms[active]->size;
  scale.reset(rate, size);
}

void SpectrumScale::reset(unsigned rate, size_t size) {
  const double binHz = double(rate) / double(size);
  for (size_t b = 0; b < bands.size(); ++b) {
    const double centre = 1000 * std::exp2((kLowestBand + int(b)) / 3.);
    Band &band = bands[b];
    if (rate == 0 || centre >= rate / 2.) {
      band = {};
      continue;
    }
    const double lo = centre * std::exp2(-1 / 6.),
                 hi = centre * std::exp2(1 / 6.);
    band.first = std::max<size_t>(1, size_t(std::ceil(lo / binHz)));
    band.end = std::min(size / 2, size_t(std::ceil(hi / binHz)));
    if (band.first >= band.end) {
      band.first = std::clamp<size_t>(size_t(std::lround(centre / binHz)), 1,
                                      size / 2 - 1);
      band.end = band.first + 1;
    }
  }
}

void SpectrumAnalyzer::feed(const double *left, const double *right,
                            size_t frames, double gain) {
  const double half = gain / 2;
  for (size_t i = 0; i < frames; ++i) {
    history[head] = (left[i] + right[i]) * half;
    head = (head + 1) % history.size();
  }
}

SpectrumBands SpectrumAnalyzer::analyse() {
  Transform &t = *transforms[active];
  const size_t ring = history.size();
  const size_t from = (head + ring - t.size) % ring;
  for (size_t i = 0; i < t.size; ++i)
    t.bins[i] = history[(from + i) % ring] * t.window[i];
  pffftd_transform_ordered(t.setup.get(), t.bins.get(), t.bins.get(),
                           t.work.get(), PFFFT_FORWARD);
  return scale.encodeFft({t.bins.get(), t.size}, t.fullScale);
}

namespace {
SpectrumBands encodeBands(const auto &bands, size_t bins, double fullScale,
                          const auto &power) {
  SpectrumBands out;
  for (size_t b = 0; b < bands.size(); ++b) {
    double sum = 0;
    const auto end = std::min(bands[b].end, bins);
    for (size_t k = bands[b].first; k < end; ++k)
      sum += power(k);
    const double steps = sum > 0 ? -20 * std::log10(sum / fullScale) : 255;
    out[b] = uint8_t(std::clamp(std::lround(steps), 0L, 255L));
  }
  return out;
}
} // namespace

SpectrumBands SpectrumScale::encode(std::span<const double> power,
                                    double fullScale) const {
  return encodeBands(bands, power.size(), fullScale,
                     [&](size_t k) { return power[k]; });
}

SpectrumBands SpectrumScale::encodeFft(std::span<const double> fft,
                                       double fullScale) const {
  return encodeBands(bands, fft.size() / 2, fullScale, [&](size_t k) {
    return fft[2 * k] * fft[2 * k] + fft[2 * k + 1] * fft[2 * k + 1];
  });
}
