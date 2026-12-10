#include "AudioPlayer.h"
#include "ScopedAlsaConfig.h"
#include "StateMonitor.h"
#include "WavTestData.h"
#include "dsp/output/LevelMeter.h"

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <filesystem>
#include <numbers>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {
namespace fs = std::filesystem;
using namespace std::chrono_literals;
constexpr unsigned kRate = 48000;

/// A track played on a device that plays in real time, behind a long queue,
/// at software volume zero.
class LevelMetering : public ::testing::Test {
protected:
  const fs::path directory = fs::temp_directory_path() /
                             ("kalinka-levels-" + std::to_string(getpid()));
  std::optional<ScopedAlsaConfig> alsa;
  std::optional<AudioPlayer> player;

  void SetUp() override {
    fs::create_directories(directory);
    alsa.emplace("pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM "\" }\n"
                 "pcm.paced { type kalinka_paced file \"" +
                 (directory / "played.raw").string() + "\" }\n");
    player.emplace(Config{{"output.alsa.device", "paced"},
                          {"output.alsa.latency_ms", "400"},
                          {"output.alsa.period_ms", "20"}});
    player->configureVolume("software", "");
    player->setVolume(0);
  }
  void TearDown() override {
    player.reset();
    fs::remove_all(directory);
  }

  /// Three seconds of 1 kHz, at half of full scale on the left and an eighth
  /// on the right.
  std::string tone() {
    wav_test::Bytes audio, fmt, body{'W', 'A', 'V', 'E'}, riff;
    for (unsigned i = 0; i < 3 * kRate; ++i) {
      const double wave = std::sin(2 * std::numbers::pi * 1000 * i / kRate);
      wav_test::number(audio, std::lround(16384 * wave), 2);
      wav_test::number(audio, std::lround(4096 * wave), 2);
    }
    wav_test::number(fmt, 1, 2);
    wav_test::number(fmt, 2, 2);
    wav_test::number(fmt, kRate, 4);
    wav_test::number(fmt, kRate * 4, 4);
    wav_test::number(fmt, 4, 2);
    wav_test::number(fmt, 16, 2);
    wav_test::chunk(body, "fmt ", fmt);
    wav_test::chunk(body, "data", audio);
    wav_test::chunk(riff, "RIFF", body);
    const auto file = directory / "tone.wav";
    wav_test::write(file, riff);
    return "file://" + file.string();
  }

  /// Takes what comes due for @p span; with @p fromFirst, for @p span from
  /// the first window heard, giving up after five seconds without one.
  std::vector<LevelWindow> takeFor(std::chrono::milliseconds span,
                                   bool fromFirst = false) {
    using Clock = std::chrono::steady_clock;
    const auto meter = player->levelMeter();
    std::stop_source stop;
    std::atomic<Clock::rep> deadline =
        (Clock::now() + (fromFirst ? std::chrono::milliseconds(5s) : span))
            .time_since_epoch()
            .count();
    // take() sleeps while nothing comes due: stopped at the deadline.
    std::jthread stopper([&](std::stop_token own) {
      while (!own.stop_requested() &&
             Clock::now().time_since_epoch().count() < deadline.load())
        std::this_thread::sleep_for(2ms);
      stop.request_stop();
    });
    std::vector<LevelWindow> heard;
    while (!stop.stop_requested()) {
      const auto taken = meter->take(stop.get_token(), 10ms, 0ms);
      if (fromFirst && heard.empty() && !taken.empty())
        deadline = (Clock::now() + span).time_since_epoch().count();
      heard.insert(heard.end(), taken.begin(), taken.end());
    }
    return heard;
  }

  /// Plays the tone and takes windows from the first one heard for @p span.
  std::vector<LevelWindow> heardFor(std::chrono::milliseconds span) {
    player->levelMeter()->enable(true);
    player->append(1, tone(), FormatWav);
    return takeFor(span, true);
  }
};
} // namespace

TEST_F(LevelMetering, ReadsTheLevelBeforeTheVolume) {
  const auto heard = heardFor(300ms);
  ASSERT_FALSE(heard.empty());
  const auto &window = heard.back();
  EXPECT_NEAR(window.peak[0], 0.5, 0.01);
  EXPECT_NEAR(window.peak[1], 0.125, 0.01);
  EXPECT_NEAR(window.rms[0], 0.5 / std::numbers::sqrt2, 0.01);
  EXPECT_NEAR(window.rms[1], 0.125 / std::numbers::sqrt2, 0.01);
}

TEST_F(LevelMetering, HandsWindowsOverAsTheyAreHeardNotAsTheyAreWritten) {
  // Written, the 400 ms queue would hand over 40 windows more than heard.
  const auto heard = heardFor(500ms);
  EXPECT_GE(heard.size(), 30u);
  EXPECT_LE(heard.size(), 75u);
}

TEST_F(LevelMetering, LetsWhatTheDeviceHeldGoUnheardOnStop) {
  ASSERT_FALSE(heardFor(300ms).empty());
  player->stop();
  // The 400 ms queue is dropped: no more than the fade out and what came due
  // before the stop took hold.
  EXPECT_LE(takeFor(600ms).size(), 12u);
}
