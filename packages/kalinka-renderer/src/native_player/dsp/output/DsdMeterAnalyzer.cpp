#include "dsp/output/DsdMeterAnalyzer.h"
#include "DsdTransport.h"

#include <pffft.h>
#if defined(__aarch64__)
#include <arm_neon.h>
#endif

#include <algorithm>
#include <bit>
#include <cmath>
#include <complex>
#include <numbers>
#include <stdexcept>
#include <vector>

namespace {
constexpr size_t kTaps = 8;
constexpr size_t kRms = 1024;
constexpr size_t kSpectrum = 4096;
constexpr double kPi = std::numbers::pi;
// Include the upper edge of the 20 kHz band at both rates.
constexpr double kLimit = 0.26;
constexpr double kRadius = (kTaps - 1) / 2.;
// Keep the first spectral image outside the Kaiser-Bessel main lobe.
constexpr double kBeta = 15.88;
using Response = std::array<float, kTaps>;

unsigned blocksPerSecond(unsigned rate) {
  for (unsigned base : {44100u, 48000u})
    if (rate % base == 0 && std::has_single_bit(rate / base) &&
        rate / base >= 64 && rate / base <= 1024)
      return base;
  return 0;
}

double window(double x) {
  const double t = x / kRadius;
  if (std::abs(t) >= 1)
    return 0;
  return std::cyl_bessel_i(0., kBeta * std::sqrt(1 - t * t)) * kBeta /
         (2 * kRadius * std::sinh(kBeta));
}

double response(double f) {
  const double x = 2 * kPi * f * kRadius;
  const double t = std::sqrt(kBeta * kBeta - x * x);
  return kBeta / t * std::sinh(t) / std::sinh(kBeta);
}

using Weights = std::array<double, kTaps>;

// The two-point DFTs embed a Kaiser-Bessel projection in four complex bins.
Weights bitWeights(size_t bit, size_t bytes) {
  Weights w;
  const double u = (double(bit) + .5) / double(bytes * 4) - 1;
  for (size_t k = 0; k < kTaps; k += 2) {
    const double x = u + kRadius - double(k);
    const double a = window(x), b = window(x - 1);
    w[k] = (a + b) / double(bytes * 4);
    w[k + 1] = (a - b) / double(bytes * 4);
  }
  return w;
}

using Nibbles = std::array<Response, 16>;

std::vector<Nibbles> nibbleTable(size_t bytes) {
  std::vector<Nibbles> result(2 * bytes);
  for (size_t i = 0; i < result.size(); ++i) {
    std::array<Weights, 4> bits;
    for (size_t b = 0; b < 4; ++b)
      bits[b] = bitWeights(4 * i + b, bytes);
    for (size_t x = 0; x < 16; ++x) {
      for (size_t k = 0; k < kTaps; ++k) {
        double sum = 0;
        for (size_t b = 0; b < 4; ++b)
          sum += (x & (8 >> b)) ? bits[b][k] : -bits[b][k];
        result[i][x][k] = float(sum);
      }
    }
  }
  return result;
}

using Moments = std::array<int16_t, 4>;
using Matrix = std::array<Response, 4>;

// Orthogonal on the 32 bit positions. The largest absolute sum is 11296.
constexpr Moments basis(int bit) {
  const int x = 2 * bit - 31;
  return {1, int16_t(x), int16_t((x * x - 341) / 4),
          int16_t(x * (x * x - 613) / 12)};
}

constexpr auto kMoments = [] {
  std::array<std::array<Moments, 256>, 4> table{};
  for (int i = 0; i < 4; ++i) {
    for (int b = 0; b < 8; ++b) {
      const auto v = basis(8 * i + b);
      for (int x = 0; x < 256; ++x)
        for (int j = 0; j < 4; ++j)
          table[i][x][j] += (x & (128 >> b)) ? v[j] : -v[j];
    }
  }
  return table;
}();

// Above DSD128 a cubic fits each word and the shared byte table stays in L1.
std::vector<Matrix> wordTable(size_t bytes) {
  std::vector<Matrix> result(bytes / 4);
  for (size_t i = 0; i < result.size(); ++i) {
    std::array<Weights, 4> weights{};
    std::array<double, 4> norm{};
    for (int b = 0; b < 32; ++b) {
      const auto v = basis(b);
      const auto bit = bitWeights(32 * i + b, bytes);
      for (size_t j = 0; j < 4; ++j) {
        norm[j] += v[j] * v[j];
        for (size_t k = 0; k < kTaps; ++k)
          weights[j][k] += v[j] * bit[k];
      }
    }
    for (size_t j = 0; j < 4; ++j)
      for (size_t k = 0; k < kTaps; ++k)
        result[i][j][k] = float(weights[j][k] / norm[j]);
  }
  return result;
}

/// Four real moments of one 32-bit word in chronological byte order.
struct Word {
#if defined(__aarch64__)
  int16x4_t v{};
  void add(size_t i, uint8_t byte) {
    v = vadd_s16(v, vld1_s16(kMoments[i][byte].data()));
  }
#else
  Moments v{};
  void add(size_t i, uint8_t byte) {
    const auto &a = kMoments[i][byte];
    for (size_t j = 0; j < 4; ++j)
      v[j] += a[j];
  }
#endif
};

/// Accumulates Fourier coefficients directly from either table.
struct BlockSum {
#if defined(__aarch64__)
  float32x4_t first{}, second{};
  void add(const Nibbles *table, uint8_t byte) {
    const auto &a = table[0][byte >> 4], &b = table[1][byte & 15];
    first =
        vaddq_f32(first, vaddq_f32(vld1q_f32(a.data()), vld1q_f32(b.data())));
    second = vaddq_f32(
        second, vaddq_f32(vld1q_f32(a.data() + 4), vld1q_f32(b.data() + 4)));
  }
  void add(const Matrix &matrix, const Word &word) {
    const auto v = vcvtq_f32_s32(vmovl_s16(word.v));
    for (size_t j = 0; j < 4; ++j) {
      first = vfmaq_n_f32(first, vld1q_f32(matrix[j].data()), v[j]);
      second = vfmaq_n_f32(second, vld1q_f32(matrix[j].data() + 4), v[j]);
    }
  }
  Response result() const {
    Response out;
    vst1q_f32(out.data(), first);
    vst1q_f32(out.data() + 4, second);
    return out;
  }
#else
  Response sum{};
  void add(const Nibbles *table, uint8_t byte) {
    const auto &a = table[0][byte >> 4], &b = table[1][byte & 15];
    for (size_t k = 0; k < kTaps; ++k)
      sum[k] += a[k] + b[k];
  }
  void add(const Matrix &matrix, const Word &word) {
    for (size_t j = 0; j < 4; ++j)
      for (size_t k = 0; k < kTaps; ++k)
        sum[k] += word.v[j] * matrix[j][k];
  }
  Response result() const { return sum; }
#endif
};

/// Keep the overlap circular within each measurement window.
template <size_t Size> struct History {
  std::array<Response, Size> pairs{};
  size_t head = 0;

  void push(const Response &a) {
    pairs[head] = a;
    head = (head + 1) % Size;
  }

  void reset() {
    pairs.fill({});
    head = 0;
  }

  void combine(float *data) const {
    std::fill_n(data, 2 * Size + kTaps, 0.f);
    for (size_t i = 0; i < Size; ++i) {
      const auto &r = pairs[(head + i) % Size];
      for (size_t j = 0; j < kTaps; ++j)
        data[2 * i + j] += r[j];
    }
    for (size_t j = 0; j < kTaps - 2; ++j)
      data[j] += data[2 * Size + j];
  }
};

struct FreeAligned {
  void operator()(float *p) const { pffft_aligned_free(p); }
};
using Buffer = std::unique_ptr<float[], FreeAligned>;

/// One complex FFT resolves both real projections via conjugate symmetry.
template <size_t Size> class Transform {
  static constexpr size_t bins = size_t(2 * Size * kLimit) + 1;
  std::unique_ptr<PFFFT_Setup, decltype(&pffft_destroy_setup)> plan{
      pffft_new_setup(Size, PFFFT_COMPLEX), pffft_destroy_setup};
  Buffer data{static_cast<float *>(
      pffft_aligned_malloc(sizeof(float) * (2 * Size + kTaps)))};
  Buffer work{
      static_cast<float *>(pffft_aligned_malloc(sizeof(float) * 2 * Size))};
  struct Twiddle {
    float plus, minus;
    std::complex<float> phase;
  };
  std::array<Twiddle, bins> twiddle;
  std::array<double, bins - 1> power;

public:
  explicit Transform(size_t bytes) {
    if (!plan || !data || !work)
      throw std::bad_alloc();
    for (size_t k = 0; k < bins; ++k) {
      const double f = double(k) / (2 * Size);
      const double x = std::cos(kPi * f), y = std::sin(kPi * f);
      const double scale = 0.25 / (Size * response(f));
      // Undo the kernel delay and the half-bit offset in bitWeights().
      twiddle[k] = {
          float((x + y) * scale), float((x - y) * scale),
          std::polar(1.f, float(2 * kPi * f * (2 + .5 / (bytes * 4))))};
    }
  }

  std::span<const double> analyse(const History<Size> &h) {
    h.combine(data.get());
    pffft_transform_ordered(plan.get(), data.get(), data.get(), work.get(),
                            PFFFT_FORWARD);
    const auto bin = [&](size_t i) {
      const auto &w = twiddle[i];
      const size_t j = (Size - i) % Size;
      return std::complex<float>(w.plus * data[2 * i] + w.minus * data[2 * j],
                                 w.plus * data[2 * i + 1] -
                                     w.minus * data[2 * j + 1]) *
             w.phase;
    };
    // Applying Hann to adjacent bins keeps the window at one-bit resolution.
    auto prev = std::conj(bin(1)), cur = bin(0);
    for (size_t k = 0; k < power.size(); ++k) {
      const auto next = bin(k + 1);
      power[k] = std::norm(.5f * cur - .25f * (prev + next));
      prev = cur;
      cur = next;
    }
    return power;
  }
};
} // namespace

struct DsdMeterAnalyzer::Impl {
  const StreamAudioFormat format;
  const unsigned rate;
  const size_t bytes;
  std::vector<Nibbles> nibbles;
  std::vector<Matrix> words;
  Transform<kRms> shortFft;
  History<kRms> left, right;
  struct Spectrum {
    Transform<kSpectrum> fft;
    History<kSpectrum> mono;
    SpectrumScale scale;
    Spectrum(size_t bytes, unsigned rate) : fft(bytes) {
      scale.reset(2 * rate, 2 * kSpectrum);
    }
  };
  std::unique_ptr<Spectrum> spectrum;

  explicit Impl(const StreamAudioFormat &f)
      : format(f), rate(blocksPerSecond(f.dsdSampleRate)),
        bytes(f.dsdSampleRate / rate / 8), shortFft(bytes) {
    if (bytes <= 16)
      nibbles = nibbleTable(bytes);
    else
      words = wordTable(bytes);
  }

  template <size_t Width, size_t Payload, size_t Offset, bool Big>
  void blocks(std::span<const uint8_t> input) {
    const size_t stride = Width * format.channels;
    const size_t other = stride - Width;
    const size_t block = stride * (bytes / Payload);
    for (size_t i = 0; i < input.size(); i += block) {
      BlockSum sumLeft, sumRight;
      for (size_t p = 0; p < bytes; p += 4) {
        const auto *word = input.data() + i + p / Payload * stride + Offset;
        const auto at = [&](size_t b) {
          return word + b / Payload * stride +
                 (Big ? b % Payload : Payload - 1 - b % Payload);
        };
        if (!words.empty()) {
          Word l, r;
          for (size_t b = 0; b < 4; ++b) {
            const auto *src = at(b);
            l.add(b, src[0]);
            r.add(b, src[other]);
          }
          sumLeft.add(words[p / 4], l);
          sumRight.add(words[p / 4], r);
        } else {
          for (size_t b = 0; b < 4; ++b) {
            const auto *src = at(b);
            const auto *weights = nibbles.data() + 2 * (p + b);
            sumLeft.add(weights, src[0]);
            sumRight.add(weights, src[other]);
          }
        }
      }
      const auto l = sumLeft.result(), r = sumRight.result();
      left.push(l);
      right.push(r);
      if (spectrum) {
        Response mix;
        for (size_t j = 0; j < kTaps; ++j)
          mix[j] = (l[j] + r[j]) * .5f;
        spectrum->mono.push(mix);
      }
    }
  }

  void feed(std::span<const uint8_t> input) {
    const size_t frameBytes = sampleSize(format.sampleFormat) * format.channels;
    if (input.size() != frameBytes * (format.sampleRate / 100))
      throw std::invalid_argument("Expected a 10 ms DSD meter window");
    switch (format.sampleFormat) {
    case DSD_U8:
      return blocks<1, 1, 0, true>(input);
    case DSD_U16_BE:
      return blocks<2, 2, 0, true>(input);
    case DSD_U16_LE:
      return blocks<2, 2, 0, false>(input);
    case DSD_U32_BE:
      return blocks<4, 4, 0, true>(input);
    case DSD_U32_LE:
      return blocks<4, 4, 0, false>(input);
    case DOP24_3LE:
      return blocks<3, 2, 0, false>(input);
    case DOP24_LE:
      return blocks<4, 2, 0, false>(input);
    case DOP32_LE:
      return blocks<4, 2, 1, false>(input);
    default:
      return;
    }
  }

  float rms(const History<kRms> &channel) {
    const auto p = shortFft.analyse(channel);
    double energy = p[0];
    // Include the Hann skirt of a tone at 20 kHz.
    for (size_t k = 1; k <= 20200 * kRms / rate; ++k)
      energy += 2 * p[k];
    return float(std::sqrt(energy * 8. / 3));
  }
};

bool DsdMeterAnalyzer::supports(const StreamAudioFormat &f) {
  return isDsd(f.sampleFormat) && f.sampleFormat != DSD_RAW &&
         sampleSize(f.sampleFormat) && (f.channels == 1 || f.channels == 2) &&
         blocksPerSecond(f.dsdSampleRate) &&
         uint64_t(f.sampleRate) * dsdBitsPerFrame(f.sampleFormat) ==
             f.dsdSampleRate;
}

DsdMeterAnalyzer::DsdMeterAnalyzer(const StreamAudioFormat &format,
                                   bool spectrum) {
  if (!supports(format))
    throw std::invalid_argument("Unsupported DSD meter format");
  impl = std::make_unique<Impl>(format);
  enableSpectrum(spectrum);
}

DsdMeterAnalyzer::~DsdMeterAnalyzer() = default;

void DsdMeterAnalyzer::enableSpectrum(bool enabled) {
  if (!enabled)
    impl->spectrum.reset();
  else if (!impl->spectrum)
    impl->spectrum = std::make_unique<Impl::Spectrum>(impl->bytes, impl->rate);
}

void DsdMeterAnalyzer::reset() {
  impl->left.reset();
  impl->right.reset();
  if (impl->spectrum)
    impl->spectrum->mono.reset();
}

void DsdMeterAnalyzer::feed(std::span<const uint8_t> packed) {
  impl->feed(packed);
}

std::array<float, 2> DsdMeterAnalyzer::rms() {
  const auto l = impl->rms(impl->left);
  return {l, impl->format.channels == 1 ? l : impl->rms(impl->right)};
}

std::optional<SpectrumBands> DsdMeterAnalyzer::spectrum() {
  if (!impl->spectrum)
    return std::nullopt;
  auto &s = *impl->spectrum;
  return s.scale.encode(s.fft.analyse(s.mono), 3. / 32);
}
