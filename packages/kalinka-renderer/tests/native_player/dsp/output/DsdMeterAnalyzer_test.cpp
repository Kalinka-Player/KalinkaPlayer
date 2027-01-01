#include "Analysis.h"
#include "DsdTransport.h"
#include "SigmaDelta.h"
#include "Signals.h"
#include "dsp/output/DsdMeterAnalyzer.h"
#include "dsp/output/LevelMeter.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <numbers>
#include <random>

namespace {
using namespace std::chrono_literals;
using Bytes = std::vector<uint8_t>;
constexpr unsigned kRate = 2822400;
constexpr auto now = LevelMeter::Clock::time_point{} + 10s;

StreamAudioFormat format(AudioSampleFormat f, unsigned rate = kRate,
                         unsigned channels = 2) {
  return {rate / dsdBitsPerFrame(f), channels, unsigned(sampleBits(f)), f,
          rate};
}

size_t frames(const StreamAudioFormat &f) { return f.sampleRate / 100; }

Bytes stereo(const Bytes &left, const Bytes &right) {
  Bytes out(left.size() * 2);
  for (size_t i = 0; i < left.size(); ++i) {
    out[2 * i] = left[i];
    out[2 * i + 1] = right[i];
  }
  return out;
}

Bytes tone(unsigned rate = kRate, double hz = 1000, double amplitude = .5) {
  const unsigned multiple = rate % 44100 == 0 ? rate / 44100 : rate / 48000;
  return harness::packMsbFirst(
      harness::SigmaDelta(7, multiple)
          .modulate(harness::sine(hz, rate, rate / 10, amplitude)));
}

void feedTen(DsdMeterAnalyzer &analyzer, const Bytes &packed) {
  const size_t n = packed.size() / 10;
  for (size_t i = 0; i < 10; ++i)
    analyzer.feed(std::span(packed).subspan(i * n, n));
}
} // namespace

TEST(DsdMeterAnalyzer,
     EveryTransportMeasuresTheSamePayloadAndLeavesItUntouched) {
  const auto input = stereo(tone(), tone(kRate, 4000, .125));
  for (auto f : {DSD_U8, DSD_U16_LE, DSD_U16_BE, DSD_U32_LE, DSD_U32_BE,
                 DOP24_LE, DOP24_3LE, DOP32_LE}) {
    SCOPED_TRACE(sampleFormatToString(f));
    const auto out = format(f);
    auto packed = packDsd(input, 2, f, 1);
    const auto original = packed;
    DsdMeterAnalyzer analyzer(out, true);
    feedTen(analyzer, packed);
    const auto levels = analyzer.rms();
    EXPECT_NEAR(levels[0], .5 / std::numbers::sqrt2, 1e-5);
    EXPECT_NEAR(levels[1], .125 / std::numbers::sqrt2, 1e-5);
    const auto bands = analyzer.spectrum().value();
    EXPECT_EQ(bands[17], 24);
    EXPECT_EQ(bands[23], 48);
    EXPECT_TRUE(packed == original);
    uint64_t marker = 0;
    stampDopMarkers(packed, 2, f, marker);
    analyzer.reset();
    feedTen(analyzer, packed);
    EXPECT_EQ(analyzer.rms(), levels);
    EXPECT_EQ(analyzer.spectrum(), bands);
  }
}

TEST(DsdMeterAnalyzer, MonoAndBothRateFamilies) {
  for (auto rate : {2822400u, 6144000u, 11289600u}) {
    SCOPED_TRACE(rate);
    DsdMeterAnalyzer analyzer(format(DSD_U8, rate, 1), true);
    feedTen(analyzer, tone(rate, 20000, .25));
    const auto levels = analyzer.rms();
    EXPECT_NEAR(levels[0], .25 / std::numbers::sqrt2, 1e-5);
    EXPECT_EQ(levels[0], levels[1]);
    EXPECT_EQ(analyzer.spectrum().value()[30], 24);
  }
}

TEST(DsdMeterAnalyzer,
     RejectsUltrasonicNoiseAndOppositePolarityCancelsOnlyInMono) {
  DsdMeterAnalyzer analyzer(format(DSD_U8), true);
  const auto source = tone();
  auto opposite = source;
  for (auto &b : opposite)
    b = ~b;
  feedTen(analyzer, stereo(source, opposite));
  for (auto level : analyzer.rms())
    EXPECT_NEAR(level, .5 / std::numbers::sqrt2, 1e-5);
  const auto cancelled = analyzer.spectrum().value();
  for (auto band : cancelled)
    EXPECT_EQ(band, 255);
  const auto ultrasonic = tone(kRate, 50000, .1);
  feedTen(analyzer, stereo(ultrasonic, ultrasonic));
  for (auto level : analyzer.rms())
    EXPECT_LT(level, 1e-6);
  const auto high = analyzer.spectrum().value();
  for (auto band : high)
    EXPECT_GT(band, 200);
}

TEST(DsdMeterAnalyzer, AgreesWithAFullRateOneBitTransform) {
  for (unsigned multiple : {1u, 2u, 4u}) {
    const auto rate = kRate * multiple;
    const size_t shortSize = 65536 * multiple, longSize = 4 * shortSize;
    SCOPED_TRACE(rate);
    std::mt19937 random(236);
    Bytes raw(rate / 80);
    for (auto &value : raw)
      value = uint8_t(random());
    DsdMeterAnalyzer analyzer(format(DSD_U8, rate, 1), true);
    feedTen(analyzer, raw);
    const auto power = [&](size_t size) {
      std::vector<double> data(size);
      for (size_t i = 0; i < size; ++i) {
        auto byte = raw[raw.size() - size / 8 + i / 8];
        double sign = (byte & (128 >> (i % 8))) ? 1. : -1.;
        data[i] =
            sign * (.5 - .5 * std::cos(2 * std::numbers::pi * i / size)) / size;
      }
      const auto bins = harness::realSpectrum(data, size);
      std::vector<double> p;
      for (const auto &bin : bins)
        p.push_back(std::norm(bin));
      return p;
    };
    const auto shortPower = power(shortSize);
    double energy = shortPower[0];
    for (size_t k = 1; k <= 20200ULL * shortSize / rate; ++k)
      energy += 2 * shortPower[k];
    EXPECT_NEAR(analyzer.rms()[0], std::sqrt(energy * 8 / 3), 1e-6);
    SpectrumScale scale;
    scale.reset(rate, longSize);
    EXPECT_EQ(analyzer.spectrum(), scale.encode(power(longSize), 3. / 32));
  }
}

TEST(DsdMeterAnalyzer, OnlyDeviceFormatsAndWholeWindows) {
  EXPECT_FALSE(DsdMeterAnalyzer::supports(format(DSD_RAW)));
  EXPECT_FALSE(DsdMeterAnalyzer::supports(format(DSD_U8, kRate, 3)));
  auto f = format(DOP32_LE);
  f.sampleRate /= 2;
  EXPECT_FALSE(DsdMeterAnalyzer::supports(f));
  DsdMeterAnalyzer analyzer(format(DSD_U8), false);
  EXPECT_THROW(analyzer.feed({}), std::invalid_argument);
  EXPECT_FALSE(analyzer.spectrum());
}

TEST(DsdMetering, PackedDoPPayloadMatchesNativeAcrossPartialReads) {
  std::mt19937 random(32);
  for (const unsigned channels : {1u, 2u}) {
    Bytes raw(kRate / 8 * channels / 10);
    for (auto &b : raw)
      b = uint8_t(random());
    std::vector<LevelWindow> reference;
    for (auto transport : {DSD_U16_LE, DOP24_LE, DOP24_3LE, DOP32_LE}) {
      SCOPED_TRACE(sampleFormatToString(transport));
      const auto f = format(transport, kRate, channels);
      const auto packed = packDsd(raw, channels, transport, 1);
      const auto stride = sampleSize(transport) * channels;
      LevelMeter meter;
      meter.enable(true, true);
      meter.setOutputFormat(f);
      for (size_t i = 0; i < packed.size() / stride; i += 31)
        meter.measureDsd(packed.data() + i * stride,
                         std::min<size_t>(31, packed.size() / stride - i));
      meter.written(0, f.sampleRate, now);
      const auto windows = meter.heardBy(now);
      ASSERT_EQ(windows.size(), 10u);
      if (transport == DSD_U16_LE)
        reference = windows;
      else
        EXPECT_EQ(windows, reference);
    }
  }
}

TEST(DsdMetering, RecycledBuffersSurviveMoreThanAQueueOfUnheardAudio) {
  const auto f = format(DSD_U32_LE);
  const auto n = frames(f);
  const Bytes loud(n * 8, 0xff), idle(n * 8, 0x69);
  LevelMeter meter;
  meter.setOutputFormat(f);
  meter.enable(true);
  for (size_t i = 0; i < 300; ++i)
    meter.measureDsd(loud.data(), n);
  meter.written(0, f.sampleRate, now);
  const auto latest = meter.heardBy(now);
  ASSERT_FALSE(latest.empty());
  EXPECT_NEAR(latest.back().rms[0], 1., 1e-5);
  for (size_t i = 0; i < 300; ++i)
    meter.measureDsd(idle.data(), n);
  meter.written(0, f.sampleRate, now + 3s);
  const auto next = meter.heardBy(now + 3s);
  ASSERT_EQ(next.size(), latest.size());
  EXPECT_LT(next.back().rms[0], 1e-5);
}

TEST(DsdMetering, OnlyCapturesWhileSubscribedAndResubscribesWithFreshHistory) {
  LevelMeter meter;
  const auto f = format(DOP24_3LE);
  const size_t n = frames(f);
  const auto a = tone();
  const auto bytes = packDsd(stereo(a, a), 2, f.sampleFormat, 1);
  const auto idle =
      packDsd(Bytes(bytes.size() * 2 / 3, 0x69), 2, f.sampleFormat, 0);
  meter.setOutputFormat(f);
  meter.measureDsd(bytes.data(), 10 * n);
  EXPECT_FALSE(meter.awaitsTiming());
  meter.enable(true);
  meter.measureDsd(bytes.data(), 10 * n);
  meter.written(0, f.sampleRate, now);
  const auto vu = meter.heardBy(now);
  ASSERT_EQ(vu.size(), 10u);
  for (const auto &window : vu) {
    EXPECT_EQ(window.length, 10ms);
    EXPECT_FALSE(window.spectrum);
    EXPECT_EQ(window.peak, (std::array<float, 2>{}));
  }
  EXPECT_NEAR(vu.back().rms[0], .5 / std::numbers::sqrt2, 1e-5);
  meter.enable(true, true);
  meter.measureDsd(bytes.data(), 9 * n + n / 2);
  meter.written(0, f.sampleRate, now);
  const auto both = meter.heardBy(now);
  ASSERT_EQ(both.size(), 9u);
  ASSERT_TRUE(both.back().spectrum);
  EXPECT_EQ(both.back().spectrum.value()[17], 12);
  EXPECT_EQ(both[0].spectrum, both[1].spectrum);
  EXPECT_NE(both[1].spectrum, both[2].spectrum);
  meter.measureDsd(bytes.data(), n);
  meter.written(0, f.sampleRate, now);
  meter.enable(false, true);
  meter.measureDsd(bytes.data(), 10 * n);
  EXPECT_FALSE(meter.awaitsTiming());
  EXPECT_TRUE(meter.heardBy(now).empty());
  meter.enable(true);
  meter.measureDsd(idle.data(), n - 1);
  EXPECT_FALSE(meter.awaitsTiming());
  meter.measureDsd(idle.data() + 6 * (n - 1), 1);
  meter.written(0, f.sampleRate, now);
  const auto fresh = meter.heardBy(now);
  ASSERT_EQ(fresh.size(), 1u);
  EXPECT_LT(fresh[0].rms[0], 1e-5);
  EXPECT_FALSE(fresh[0].spectrum);
}

TEST(DsdMetering, SpectrumChangesKeepPendingWindowsAndVuHistory) {
  LevelMeter meter;
  const auto f = format(DOP32_LE);
  const auto n = frames(f);
  const Bytes full(5 * n * 8, 0xff);
  meter.setOutputFormat(f);
  meter.enable(true);
  meter.measureDsd(full.data(), 4 * n + n / 2);
  meter.written(n + n / 2, f.sampleRate, now);
  ASSERT_EQ(meter.heardBy(now).size(), 3u);
  meter.enable(true, true);
  const auto queued = meter.heardBy(now + 10ms);
  ASSERT_EQ(queued.size(), 1u);
  EXPECT_NEAR(queued.front().rms[0], 1., 1e-5);
  EXPECT_TRUE(queued.front().spectrum);
  meter.measureDsd(full.data(), n - n / 2);
  EXPECT_TRUE(meter.awaitsTiming());
  meter.enable(true, true);
  EXPECT_TRUE(meter.awaitsTiming());
  meter.written(n, f.sampleRate, now + 10ms);
  meter.enable(true);
  const auto vu = meter.heardBy(now + 20ms);
  ASSERT_EQ(vu.size(), 1u);
  EXPECT_FALSE(vu.front().spectrum);
  EXPECT_NEAR(vu.front().rms[0], 1., 1e-5);
}

TEST(DsdMetering,
     UnsubscribingBeforeAWriteCancelsTimingAndDiscardsThePartialWindow) {
  LevelMeter meter;
  const auto f = format(DSD_U32_LE);
  const size_t n = frames(f);
  const Bytes loud(2 * n * 8, 0xff);
  const Bytes idle(n * 8, 0x69);
  meter.setOutputFormat(f);
  meter.enable(true, true);
  meter.measureDsd(loud.data(), n + n / 2);
  ASSERT_TRUE(meter.awaitsTiming());
  meter.enable(false);
  EXPECT_FALSE(meter.awaitsTiming());
  meter.measureDsd(loud.data(), n);
  meter.enable(true);
  EXPECT_FALSE(meter.awaitsTiming());
  meter.written(0, f.sampleRate, now);
  EXPECT_TRUE(meter.heardBy(now).empty());
  meter.measureDsd(idle.data(), n);
  meter.written(0, f.sampleRate, now);
  const auto fresh = meter.heardBy(now);
  ASSERT_EQ(fresh.size(), 1u);
  EXPECT_LT(fresh[0].rms[0], 1e-5);
  EXPECT_FALSE(fresh[0].spectrum);
}

TEST(DsdMetering, ChangingFormatAtTheSameFrameRateStartsFresh) {
  LevelMeter meter;
  const auto f = format(DSD_U32_LE);
  const size_t n = frames(f);
  const Bytes loud(n * 8, 0xff);
  const std::vector<double> pcm(n, .25);
  const StreamAudioFormat other{f.sampleRate, 2, 16, PCM16_LE};
  meter.enable(true);
  meter.setOutputFormat(other);
  meter.measure(pcm.data(), pcm.data(), n / 2, f.sampleRate);
  meter.setOutputFormat(f);
  meter.measureDsd(loud.data(), n);
  meter.written(0, f.sampleRate, now);
  ASSERT_EQ(meter.heardBy(now).size(), 1u);
  meter.measureDsd(loud.data(), n / 2);
  meter.setOutputFormat(other);
  meter.measure(pcm.data(), pcm.data(), n, f.sampleRate);
  meter.written(0, f.sampleRate, now);
  const auto fresh = meter.heardBy(now);
  ASSERT_EQ(fresh.size(), 1u);
  EXPECT_EQ(fresh[0].rms[0], .25f);
  EXPECT_EQ(fresh[0].peak[0], .25f);
  EXPECT_EQ(fresh[0].length, 10ms);
}

TEST(DsdMetering,
     FragmentedReadsAreTimedAtTheTransportRateAndResetAfterDropOrPause) {
  LevelMeter meter;
  meter.enable(true, true);
  for (auto f : {format(DSD_U32_LE), format(DOP32_LE), format(DSD_U16_BE)}) {
    SCOPED_TRACE(sampleFormatToString(f.sampleFormat));
    meter.setOutputFormat(f);
    const auto n = frames(f), stride = f.channels * sampleSize(f.sampleFormat);
    const auto a = tone();
    const auto bytes = packDsd(stereo(a, a), 2, f.sampleFormat, 0);
    const auto copy = bytes;
    for (size_t at = 0; at < 10 * n; at += 37)
      meter.measureDsd(bytes.data() + at * stride,
                       std::min<size_t>(37, 10 * n - at));
    EXPECT_EQ(copy, bytes);
    meter.written(10 * n, f.sampleRate, now);
    EXPECT_TRUE(meter.heardBy(now + 9ms).empty());
    EXPECT_EQ(meter.heardBy(now + 10ms).size(), 1u);
    meter.drop(now + 70ms);
    const auto heard = meter.heardBy(now + 100ms);
    ASSERT_EQ(heard.size(), 6u);
    EXPECT_NEAR(heard.back().rms[0], .5 / std::numbers::sqrt2, 1e-5);
    const Bytes idle(n * stride, 0x69);
    meter.measureDsd(idle.data(), n);
    meter.written(0, f.sampleRate, now + 110ms);
    const auto after = meter.heardBy(now + 110ms);
    ASSERT_EQ(after.size(), 1u);
    EXPECT_LT(after[0].rms[0], 1e-5);
    meter.measureDsd(bytes.data(), 3 * n + 13);
    meter.written(0, f.sampleRate, now + 150ms);
    meter.pauseDsd();
    EXPECT_EQ(meter.heardBy(now + 150ms).size(), 3u);
    meter.measureDsd(idle.data(), n - 1);
    EXPECT_FALSE(meter.awaitsTiming());
    meter.measureDsd(idle.data(), 1);
    meter.written(0, f.sampleRate, now + 160ms);
    const auto resumed = meter.heardBy(now + 160ms);
    ASSERT_EQ(resumed.size(), 1u);
    EXPECT_LT(resumed[0].rms[0], 1e-5);
  }
}
