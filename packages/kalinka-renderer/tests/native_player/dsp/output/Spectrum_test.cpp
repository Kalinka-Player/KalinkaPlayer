#include "dsp/output/Spectrum.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <cmath>
#include <numbers>
#include <vector>

namespace {
/// The band centred on 1 kHz.
constexpr size_t k1kHz = 17;

std::vector<double> sine(double hz, double amplitude, unsigned rate,
                         size_t frames) {
  std::vector<double> samples(frames);
  for (size_t i = 0; i < frames; ++i)
    samples[i] =
        amplitude * std::sin(2 * std::numbers::pi * hz * double(i) / rate);
  return samples;
}

SpectrumBands analysed(const std::vector<double> &left,
                       const std::vector<double> &right, unsigned rate,
                       double gain = 1.0) {
  SpectrumAnalyzer analyzer;
  analyzer.reset(rate);
  analyzer.feed(left.data(), right.data(), left.size(), gain);
  return analyzer.analyse();
}

size_t loudest(const SpectrumBands &bands) {
  return size_t(std::ranges::min_element(bands) - bands.begin());
}
} // namespace

TEST(SpectrumAnalyzer, AFullScaleSineReadsZeroInItsBand) {
  const auto tone = sine(1000, 1.0, 48000, 8192);
  const auto bands = analysed(tone, tone, 48000);
  EXPECT_LE(bands[k1kHz], 1);
  // Two bands away, Hann leaves next to nothing.
  EXPECT_GT(bands[k1kHz - 2], 120);
  EXPECT_GT(bands[k1kHz + 2], 120);
}

TEST(SpectrumAnalyzer, CountsHalfDecibelsBelowFullScale) {
  const auto tone = sine(1000, std::pow(10, -20 / 20.), 48000, 8192);
  EXPECT_NEAR(analysed(tone, tone, 48000)[k1kHz], 40, 1);
  // The gain the output stage applies counts too.
  const auto full = sine(1000, 1.0, 48000, 8192);
  EXPECT_NEAR(analysed(full, full, 48000, 0.1)[k1kHz], 40, 1);
}

TEST(SpectrumAnalyzer, MixesLeftAndRightToMono) {
  const auto tone = sine(1000, 1.0, 48000, 8192);
  const std::vector<double> silence(tone.size());
  // Half the amplitude: 6 dB down.
  EXPECT_NEAR(analysed(tone, silence, 48000)[k1kHz], 12, 1);
}

TEST(SpectrumAnalyzer, SilenceReadsTheBottomEverywhere) {
  const std::vector<double> silence(8192);
  const auto bands = analysed(silence, silence, 44100);
  EXPECT_TRUE(std::ranges::all_of(bands, [](uint8_t b) { return b == 255; }));
}

TEST(SpectrumAnalyzer, PutsEachToneInItsOwnBand) {
  for (const auto [hz, band] :
       {std::pair{31.5, 2u}, std::pair{63.0, 5u}, std::pair{250.0, 11u},
        std::pair{4000.0, 23u}, std::pair{16000.0, 29u}}) {
    const auto tone = sine(hz, 0.5, 44100, 8192);
    EXPECT_EQ(loudest(analysed(tone, tone, 44100)), band) << hz << " Hz";
  }
}

TEST(SpectrumAnalyzer, ResolvesTheSameAtHighRates) {
  for (const unsigned rate : {96000u, 192000u}) {
    const auto tone = sine(1000, 1.0, rate, 16384);
    EXPECT_LE(analysed(tone, tone, rate)[k1kHz], 1) << rate;
    const auto low = sine(31.5, 0.5, rate, 16384);
    EXPECT_EQ(loudest(analysed(low, low, rate)), 2u) << rate;
  }
}

TEST(SpectrumAnalyzer, BandsAboveHalfTheRateReadTheBottom) {
  const auto tone = sine(1000, 1.0, 32000, 8192);
  const auto bands = analysed(tone, tone, 32000);
  // 16 kHz and 20 kHz are at or past 16 kHz.
  EXPECT_EQ(bands[29], 255);
  EXPECT_EQ(bands[30], 255);
}

TEST(SpectrumAnalyzer, ResetForgetsWhatCameBefore) {
  SpectrumAnalyzer analyzer;
  analyzer.reset(48000);
  const auto tone = sine(1000, 1.0, 48000, 8192);
  analyzer.feed(tone.data(), tone.data(), tone.size(), 1.0);
  analyzer.reset(48000);
  const auto bands = analyzer.analyse();
  EXPECT_TRUE(std::ranges::all_of(bands, [](uint8_t b) { return b == 255; }));
}
