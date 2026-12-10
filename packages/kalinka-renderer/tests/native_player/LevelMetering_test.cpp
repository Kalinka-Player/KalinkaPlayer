#include "AlsaAudioEmitter.h"
#include "AudioPlayer.h"
#include "ByteRing.h"
#include "ScopedAlsaConfig.h"
#include "StateMonitor.h"
#include "WavTestData.h"
#include "dsp/output/LevelMeter.h"
#include "dsp/output/OutputStage.h"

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

/// 1 kHz at half of full scale on both channels, handed over as the test
/// provides it: in between, its input runs dry, as a network stream's does.
class HeldSource : public AudioGraphOutputNode {
public:
  HeldSource() {
    setState({AudioGraphNodeState::STREAMING, 0,
              StreamInfo{.format = {.sampleRate = kRate,
                                    .channels = 2,
                                    .bitsPerSample = 16},
                         .streamType = StreamType::FRAMES}});
  }
  void provide(std::chrono::milliseconds span) {
    std::vector<int16_t> samples;
    for (size_t i = 0; i < kRate * span.count() / 1000; ++i, ++at) {
      const auto sample = int16_t(std::lround(
          16384 * std::sin(2 * std::numbers::pi * 1000 * double(at) / kRate)));
      samples.insert(samples.end(), {sample, sample});
    }
    buffer.write(samples.data(), samples.size() * sizeof(int16_t));
  }
  size_t read(void *data, size_t size) override {
    return buffer.read(data, size);
  }
  size_t waitForData(std::stop_token token, size_t size) override {
    return buffer.waitForData(token, size);
  }
  size_t waitForDataFor(std::stop_token token,
                        std::chrono::milliseconds timeout,
                        size_t size) override {
    return buffer.waitForDataFor(token, timeout, size);
  }

private:
  ByteRing buffer{kRate * 4 * 2};
  size_t at = 0;
};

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
  /// the first window heard, giving up after five seconds without one. From
  /// the player's meter, unless given another.
  std::vector<LevelWindow>
  takeFor(std::chrono::milliseconds span, bool fromFirst = false,
          std::shared_ptr<LevelMeter> meter = nullptr) {
    using Clock = std::chrono::steady_clock;
    if (!meter)
      meter = player->levelMeter();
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

TEST_F(LevelMetering, FadesWhatTheDeviceHeldOutOnStop) {
  ASSERT_FALSE(heardFor(300ms).empty());
  player->stop();
  const auto after = takeFor(600ms);
  ASSERT_FALSE(after.empty());
  // The last window heard holds the end of the fade: at most a third of the
  // tone's power, which a window cut off before the fade would hold all of.
  EXPECT_LT(after.back().rms[0],
            0.5 / std::numbers::sqrt2 / std::sqrt(3.0) + 0.01);
}

TEST_F(LevelMetering, TimesNothingTheDeviceHoldsUntilItStarts) {
  const auto meter = std::make_shared<LevelMeter>();
  const auto stage =
      std::make_shared<OutputStage>(std::vector<StreamAudioFormat>{});
  stage->meterTo(meter);
  const auto source = std::make_shared<HeldSource>();
  source->provide(100ms);
  const auto emitter = std::make_shared<AlsaAudioEmitter>(
      Config{{"output.alsa.device", "paced"},
             {"output.alsa.latency_ms", "400"},
             {"output.alsa.period_ms", "20"}});
  emitter->meterWith(meter);
  meter->enable(true);
  stage->connectTo(source);
  emitter->connectTo(stage);
  // 100 ms of a 400 ms queue written, and the input dry before the rest: the
  // device waits to start, and nothing it holds is heard meanwhile.
  EXPECT_TRUE(takeFor(400ms, false, meter).empty());

  source->provide(1000ms);
  const auto heard = takeFor(200ms, true, meter);
  ASSERT_FALSE(heard.empty());
  EXPECT_NEAR(heard.front().rms[0], 0.5 / std::numbers::sqrt2, 0.01);
  emitter->disconnect(stage);
}
