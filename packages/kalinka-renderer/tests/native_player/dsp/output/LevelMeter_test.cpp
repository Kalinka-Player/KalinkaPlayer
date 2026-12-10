#include "dsp/output/LevelMeter.h"

#include <gtest/gtest.h>

#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <numbers>
#include <thread>
#include <vector>

namespace {
using namespace std::chrono_literals;
using Clock = LevelMeter::Clock;

constexpr unsigned kRate = 48000;
/// Frames in one window at kRate.
constexpr size_t kWindowFrames = kRate / 100;

std::vector<double> constant(double value, size_t frames) {
  return std::vector<double>(frames, value);
}

std::vector<double> sine(double amplitude, size_t frames) {
  std::vector<double> samples(frames);
  for (size_t i = 0; i < frames; ++i)
    samples[i] =
        amplitude * std::sin(2 * std::numbers::pi * 1000.0 * double(i) / kRate);
  return samples;
}

/// Measured on, timed as heard at once, and handed over.
std::vector<LevelWindow> heard(LevelMeter &meter, const std::vector<double> &l,
                               const std::vector<double> &r,
                               double gain = 1.0) {
  meter.measure(l.data(), r.data(), l.size(), kRate, gain);
  const auto now = Clock::now();
  meter.written(0, kRate, now);
  return meter.heardBy(now);
}
} // namespace

TEST(LevelMeter, MeasuresNothingUntilEnabled) {
  LevelMeter meter;
  const auto samples = constant(0.5, kWindowFrames * 3);
  EXPECT_TRUE(heard(meter, samples, samples).empty());
  EXPECT_FALSE(meter.awaitsTiming());
}

TEST(LevelMeter, ClosesAWindowEveryTenMilliseconds) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 3 + 10);
  const auto windows = heard(meter, samples, samples);
  ASSERT_EQ(windows.size(), 3u);
  for (const auto &window : windows)
    EXPECT_EQ(window.length, 10ms);
}

TEST(LevelMeter, TakesTheSpectrumOnlyWhenAskedTo) {
  LevelMeter meter;
  const auto tone = sine(1.0, kWindowFrames * 12);
  meter.enable(true);
  for (const auto &window : heard(meter, tone, tone))
    EXPECT_FALSE(window.spectrum);

  meter.enable(true, true);
  const auto windows = heard(meter, tone, tone);
  ASSERT_EQ(windows.size(), 12u);
  for (const auto &window : windows)
    ASSERT_TRUE(window.spectrum);
  // The 1 kHz band, at full scale once ~85 ms has filled the analysis.
  EXPECT_LE((*windows.back().spectrum)[17], 1);
  EXPECT_GT((*windows.back().spectrum)[12], 100);

  meter.enable(false, true);
  EXPECT_TRUE(heard(meter, tone, tone).empty());
}

TEST(LevelMeter, RenewsTheSpectrumEveryOtherWindow) {
  LevelMeter meter;
  meter.enable(true, true);
  // Silence, then a tone from the third window on.
  auto samples = constant(0.0, kWindowFrames * 2);
  const auto tone = sine(1.0, kWindowFrames * 2);
  samples.insert(samples.end(), tone.begin(), tone.end());
  const auto windows = heard(meter, samples, samples);
  ASSERT_EQ(windows.size(), 4u);
  EXPECT_EQ(windows[0].spectrum, windows[1].spectrum);
  EXPECT_NE(windows[1].spectrum, windows[2].spectrum);
  EXPECT_EQ(windows[2].spectrum, windows[3].spectrum);
}

TEST(LevelMeter, ReadsPeakAndRmsPerChannel) {
  LevelMeter meter;
  meter.enable(true);
  const auto left = sine(0.5, kWindowFrames);
  const auto right = constant(-0.25, kWindowFrames);
  const auto windows = heard(meter, left, right);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_NEAR(windows[0].peak[0], 0.5, 1e-3);
  EXPECT_NEAR(windows[0].rms[0], 0.5 / std::numbers::sqrt2, 1e-3);
  EXPECT_FLOAT_EQ(windows[0].peak[1], 0.25f);
  EXPECT_FLOAT_EQ(windows[0].rms[1], 0.25f);
}

TEST(LevelMeter, ScalesByTheGainGiven) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.25, kWindowFrames);
  const auto windows = heard(meter, samples, samples, 2.0);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_FLOAT_EQ(windows[0].peak[0], 0.5f);
  EXPECT_FLOAT_EQ(windows[0].rms[1], 0.5f);
}

TEST(LevelMeter, AWindowSpansReads) {
  LevelMeter meter;
  meter.enable(true);
  const auto quiet = constant(0.1, kWindowFrames / 2);
  const auto loud = constant(0.8, kWindowFrames / 2);
  meter.measure(quiet.data(), quiet.data(), quiet.size(), kRate);
  EXPECT_FALSE(meter.awaitsTiming());
  meter.measure(loud.data(), loud.data(), loud.size(), kRate);
  ASSERT_TRUE(meter.awaitsTiming());
  const auto now = Clock::now();
  meter.written(0, kRate, now);
  const auto windows = meter.heardBy(now);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_FLOAT_EQ(windows[0].peak[0], 0.8f);
  EXPECT_NEAR(windows[0].rms[0], std::sqrt((0.01 + 0.64) / 2), 1e-6);
}

TEST(LevelMeter, ReadsInterleavedIntegerSamples) {
  LevelMeter meter;
  meter.enable(true);
  std::vector<int16_t> samples(kWindowFrames * 2);
  for (size_t i = 0; i < kWindowFrames; ++i) {
    samples[2 * i] = 16384;
    samples[2 * i + 1] = -8192;
  }
  meter.measure(reinterpret_cast<const uint8_t *>(samples.data()), PCM16_LE, 2,
                kWindowFrames, kRate);
  const auto now = Clock::now();
  meter.written(0, kRate, now);
  const auto windows = meter.heardBy(now);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_FLOAT_EQ(windows[0].peak[0], 0.5f);
  EXPECT_FLOAT_EQ(windows[0].peak[1], 0.25f);
}

TEST(LevelMeter, MeasuresMonoOnBothChannels) {
  LevelMeter meter;
  meter.enable(true);
  std::vector<float> samples(kWindowFrames, 0.5f);
  meter.measure(reinterpret_cast<const uint8_t *>(samples.data()),
                PCM_FLOAT32_LE, 1, kWindowFrames, kRate);
  const auto now = Clock::now();
  meter.written(0, kRate, now);
  const auto windows = meter.heardBy(now);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_EQ(windows[0].peak[0], windows[0].peak[1]);
  EXPECT_FLOAT_EQ(windows[0].rms[1], 0.5f);
}

TEST(LevelMeter, LeavesDsdAlone) {
  LevelMeter meter;
  meter.enable(true);
  std::vector<uint8_t> dsd(kWindowFrames * 2, 0x69);
  meter.measure(dsd.data(), DSD_U8, 2, kWindowFrames, kRate);
  EXPECT_FALSE(meter.awaitsTiming());
}

TEST(LevelMeter, AWindowIsHeardWhenTheDeviceReachesIt) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 2);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto now = Clock::now();
  // A 100 ms queue whose last frame closes the second window.
  meter.written(kRate / 10, kRate, now);
  EXPECT_TRUE(meter.heardBy(now + 89ms).empty());
  EXPECT_EQ(meter.heardBy(now + 90ms).size(), 1u);
  EXPECT_TRUE(meter.heardBy(now + 99ms).empty());
  EXPECT_EQ(meter.heardBy(now + 100ms).size(), 1u);
}

TEST(LevelMeter, ADropTakesTheWindowsNotYetHeard) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 4);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto now = Clock::now();
  meter.written(long(kWindowFrames * 2), kRate, now);
  meter.drop(now);
  // The two already played stay to be reported.
  EXPECT_EQ(meter.heardBy(now).size(), 2u);
}

TEST(LevelMeter, ADropForgetsTheSpectrumOfWhatItTook) {
  LevelMeter meter;
  meter.enable(true, true);
  // An odd number of windows: the next would reuse the last analysis.
  const auto tone = sine(1.0, kWindowFrames * 11);
  meter.measure(tone.data(), tone.data(), tone.size(), kRate);
  const auto now = Clock::now();
  meter.written(long(tone.size()), kRate, now);
  meter.drop(now);
  // Silence follows the drop, and that is all the spectrum hears.
  const auto quiet = constant(0.0, kWindowFrames * 2);
  const auto after = heard(meter, quiet, quiet);
  ASSERT_EQ(after.size(), 2u);
  for (const auto &window : after) {
    ASSERT_TRUE(window.spectrum);
    for (const auto band : *window.spectrum)
      EXPECT_EQ(band, 255);
  }
}

TEST(LevelMeter, AFadeOutFadesTheWindowsItCoversAndSilencesThoseAfter) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 10);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto now = Clock::now();
  // A 100 ms queue, rewritten from 50 ms on as a 10 ms fade, then silence.
  meter.written(long(samples.size()), kRate, now);
  meter.fadeOut(long(kWindowFrames * 5), long(kWindowFrames), kRate, now);
  const auto windows = meter.heardBy(now + 200ms);
  ASSERT_EQ(windows.size(), 6u);
  for (size_t i = 0; i < 5; ++i) {
    EXPECT_FLOAT_EQ(windows[i].peak[0], 0.5f) << "window " << i;
    EXPECT_FLOAT_EQ(windows[i].rms[1], 0.5f) << "window " << i;
  }
  // The fade: as loud as before at its start, a third of the power over it.
  EXPECT_FLOAT_EQ(windows[5].peak[0], 0.5f);
  EXPECT_NEAR(windows[5].rms[0], 0.5 / std::sqrt(3.0), 1e-5);
  EXPECT_NEAR(windows[5].rms[1], 0.5 / std::sqrt(3.0), 1e-5);
}

TEST(LevelMeter, AFadeOutAcrossTwoWindowsSharesItBetweenThem) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 4);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto now = Clock::now();
  meter.written(long(samples.size()), kRate, now);
  // From 15 ms: half of the second window steady, then half the fade; the
  // third window the rest of it, and cut short where it ends.
  meter.fadeOut(long(kWindowFrames * 3 / 2), long(kWindowFrames), kRate, now);
  const auto first = meter.heardBy(now + 20ms);
  ASSERT_EQ(first.size(), 2u);
  EXPECT_FLOAT_EQ(first[1].peak[0], 0.5f);
  // (5 + 10/3 · (1 - 1/8)) / 10 of the power.
  EXPECT_NEAR(first[1].rms[0], 0.5 * std::sqrt(0.5 + 7.0 / 24), 1e-5);
  const auto last = meter.heardBy(now + 25ms);
  ASSERT_EQ(last.size(), 1u);
  EXPECT_TRUE(meter.heardBy(now + 200ms).empty());
  EXPECT_EQ(last[0].length, 5ms);
  EXPECT_NEAR(last[0].peak[0], 0.25, 1e-5);
  // 10/3 · 1/8 over its 5 ms.
  EXPECT_NEAR(last[0].rms[0], 0.5 * std::sqrt(1.0 / 12), 1e-5);
}

TEST(LevelMeter, DisablingForgetsWhatWasNotTaken) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames * 2 + 7);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto now = Clock::now();
  meter.written(0, kRate, now);
  meter.enable(false);
  meter.enable(true);
  EXPECT_TRUE(meter.heardBy(now).empty());
  // The partial window was forgotten too: a full one is needed again.
  meter.measure(samples.data(), samples.data(), kWindowFrames - 1, kRate);
  EXPECT_FALSE(meter.awaitsTiming());
}

TEST(LevelMeter, ARateChangeClosesTheWindowInProgress) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames / 2);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  meter.measure(samples.data(), samples.data(), 1, 96000);
  ASSERT_TRUE(meter.awaitsTiming());
  const auto now = Clock::now();
  meter.written(0, 96000, now);
  const auto windows = meter.heardBy(now);
  ASSERT_EQ(windows.size(), 1u);
  EXPECT_EQ(windows[0].length, 5ms);
}

TEST(LevelMeter, WindowsHeardLongAgoAreNotNews) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  const auto then = Clock::now();
  meter.written(0, kRate, then);
  EXPECT_TRUE(meter.heardBy(then + 2s).empty());
}

TEST(LevelMeter, TakeWaitsForMeasuringAndStopsWithItsToken) {
  LevelMeter meter;
  std::stop_source stop;
  std::vector<LevelWindow> taken{LevelWindow{}};
  std::thread taker([&] { taken = meter.take(stop.get_token(), 1ms, 0ms); });
  std::this_thread::sleep_for(20ms);
  stop.request_stop();
  taker.join();
  EXPECT_TRUE(taken.empty());
}

TEST(LevelMeter, TakeSleepsWhileNothingIsTimedAndWakesForTheFirstWindow) {
  LevelMeter meter;
  meter.enable(true);
  std::stop_source stop;
  std::atomic<bool> returned = false;
  std::vector<LevelWindow> taken;
  std::thread taker([&] {
    taken = meter.take(stop.get_token(), 1ms, 0ms);
    returned = true;
  });
  std::this_thread::sleep_for(30ms);
  EXPECT_FALSE(returned) << "enabled, but nothing plays";

  const auto samples = constant(0.5, kWindowFrames);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  meter.written(0, kRate);
  for (int i = 0; i < 200 && !returned; ++i)
    std::this_thread::sleep_for(5ms);
  EXPECT_TRUE(returned);
  stop.request_stop();
  taker.join();
  EXPECT_EQ(taken.size(), 1u);
}

TEST(LevelMeter, TakeHandsOverWhatIsHeardWithinTheLead) {
  LevelMeter meter;
  meter.enable(true);
  const auto samples = constant(0.5, kWindowFrames);
  meter.measure(samples.data(), samples.data(), samples.size(), kRate);
  meter.written(long(kRate / 20), kRate);
  std::stop_source stop;
  EXPECT_EQ(meter.take(stop.get_token(), 1ms, 100ms).size(), 1u);
}
