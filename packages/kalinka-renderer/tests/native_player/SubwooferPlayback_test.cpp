#include "AudioPlayer.h"
#include "PlaybackPcm.h"
#include "ScopedAlsaConfig.h"
#include "StateMonitor.h"
#include "WavTestData.h"
#include "dsp/fir/LiveFir.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <numbers>
#include <unistd.h>

namespace {
namespace fs = std::filesystem;
using namespace std::chrono_literals;
constexpr unsigned rate = 48000;

class SubwooferPlayback : public ::testing::Test {
protected:
  const fs::path directory = fs::temp_directory_path() /
                             ("kalinka-subwoofer-" + std::to_string(getpid()));
  const fs::path capture = directory / "speakers.wav";

  void SetUp() override { fs::create_directories(directory); }
  void TearDown() override { fs::remove_all(directory); }

  /// One second each of left treble, right treble and bass on both inputs.
  fs::path speakerTest() {
    wav_test::Bytes audio, fmt, body{'W', 'A', 'V', 'E'}, riff;
    for (const auto hz : {1000, 2000, 20}) {
      for (unsigned i = 0; i < rate; ++i) {
        const auto sample =
            std::lround(8192 * std::sin(2 * std::numbers::pi * hz * i / rate));
        wav_test::number(audio, hz == 2000 ? 0 : sample, 2);
        wav_test::number(audio, hz == 1000 ? 0 : sample, 2);
      }
    }
    wav_test::number(fmt, 1, 2);
    wav_test::number(fmt, 2, 2);
    wav_test::number(fmt, rate, 4);
    wav_test::number(fmt, rate * 4, 4);
    wav_test::number(fmt, 4, 2);
    wav_test::number(fmt, 16, 2);
    wav_test::chunk(body, "fmt ", fmt);
    wav_test::chunk(body, "data", audio);
    wav_test::chunk(riff, "RIFF", body);
    const auto file = directory / "input.wav";
    wav_test::write(file, riff);
    return file;
  }

  void checkCapture(std::string map, unsigned channels,
                    std::array<unsigned, 3> outputs, bool subwoofer = true) {
    const ScopedAlsaConfig alsa{
        "pcm.capture { type file slave.pcm { type null } "
        "file \"" +
        capture.string() + "\" format wav }"};
    AudioPlayer player({{"output.alsa.device", "capture"},
                        {kSubwooferEnabled, subwoofer ? "true" : "false"},
                        {kSubwooferMap, map}},
                       std::make_shared<LiveFir>());
    auto monitor = player.monitor();
    player.append(1, "file://" + speakerTest().string(), FormatWav);
    bool heard = false, finished = false;
    const auto deadline = std::chrono::steady_clock::now() + 5s;
    while (const auto state = monitor->waitStateUntil(deadline)) {
      ASSERT_NE(state->state, AudioGraphNodeState::ERROR) << state->toString();
      if (state->state == AudioGraphNodeState::STREAMING && state->deviceInfo) {
        heard = true;
        EXPECT_EQ(state->deviceInfo->format.channels, channels);
        EXPECT_EQ(state->deviceInfo->format.sampleFormat, PCM16_LE);
        ASSERT_TRUE(state->streamInfo);
        const auto path = player.signalPath(
            *state->streamInfo, state->deviceInfo->format, state->streamId);
        const auto hasStep = [&](std::string_view name, bool bitPerfect) {
          return std::ranges::any_of(path.steps, [&](const SignalStep &step) {
            return step.name == name && step.bitPerfect == bitPerfect;
          });
        };
        EXPECT_EQ(hasStep("2.1 crossover", false), subwoofer);
        EXPECT_EQ(hasStep("Channel mapping", true), !subwoofer);
      }
      if (state->state == AudioGraphNodeState::FINISHED) {
        finished = true;
        EXPECT_EQ(state->position, 3000);
        break;
      }
    }
    ASSERT_TRUE(heard && finished);
    player.stop();

    std::ifstream in(capture, std::ios::binary);
    const std::vector<char> wav{std::istreambuf_iterator<char>(in), {}};
    const size_t bytes = 3 * rate * channels * sizeof(int16_t);
    ASSERT_GE(wav.size(), bytes + 44);
    ASSERT_EQ(std::string_view(wav.data(), 4), "RIFF");
    const char *data = wav.data() + wav.size() - bytes;
    ASSERT_EQ(std::string_view(data - 8, 4), "data");
    // LR4 gains at 1 kHz, 2 kHz and 20 Hz with an 80 Hz crossover.
    constexpr double expected[3][3] = {
        {8191.7, 0, 0.17}, {0, 8192, 0.01}, {31.88, 31.88, 8160.12}};
    for (unsigned part = 0; part < 3; ++part) {
      for (unsigned ch = 0; ch < channels; ++ch) {
        SCOPED_TRACE(::testing::Message()
                     << "second " << part << ", output " << ch + 1);
        double squares = 0;
        for (unsigned i = rate / 2; i < rate; ++i) {
          int16_t sample;
          std::memcpy(&sample,
                      data +
                          ((part * rate + i) * channels + ch) * sizeof(sample),
                      sizeof(sample));
          if (!subwoofer) {
            const unsigned hz = std::array{1000, 2000, 20}[part];
            const bool active = (ch == outputs[0] && part != 1) ||
                                (ch == outputs[1] && part != 0);
            const auto expectedSample =
                active ? std::lround(8192 * std::sin(2 * std::numbers::pi * hz *
                                                     i / rate))
                       : 0;
            ASSERT_EQ(sample, expectedSample) << "frame " << i;
          }
          squares += double(sample) * sample;
        }
        if (!subwoofer)
          continue;
        const auto speaker = std::ranges::find(outputs, ch);
        if (speaker == outputs.end())
          EXPECT_EQ(squares, 0);
        else
          EXPECT_NEAR(std::sqrt(4 * squares / rate),
                      expected[part][speaker - outputs.begin()], 2);
      }
    }
  }
};
} // namespace

TEST_F(SubwooferPlayback, ThreeChannelWav) {
  checkCapture("L R SUB", 3, {0, 1, 2});
  if (const char *file = std::getenv("KALINKA_TEST_21_WAV");
      file && !HasFailure())
    ASSERT_TRUE(fs::copy_file(capture, file));
}

TEST_F(SubwooferPlayback, EightOutputsWithUnusedAndReorderedJacks) {
  checkCapture("- SUB - - R - - L", 8, {7, 4, 1});
}

TEST_F(SubwooferPlayback, FullRangeStereoSwapsLeftAndRight) {
  checkCapture("R L", 2, {1, 0, SpeakerMap::unassigned}, false);
}

TEST_F(SubwooferPlayback, FullRangeStereoOnEightOutputsSilencesSubwoofer) {
  checkCapture("- SUB - - R - - L", 8, {7, 4, 1}, false);
}

TEST_F(SubwooferPlayback, StereoOnlyDeviceRefusesAutomaticDownmix) {
  const ScopedAlsaConfig alsa{
      "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM "\" }\n"
      "pcm.stereo { type kalinka_paced file \"" +
      (directory / "stereo.raw").string() +
      "\" }\n"
      "pcm.converted { type plug slave.pcm stereo }"};
  const auto counts = probePcmChannelCounts("converted");
  ASSERT_TRUE(counts);
  EXPECT_EQ(*counts, (std::vector<unsigned>{1, 2}));
  EXPECT_FALSE(probePcmChannelCounts("missing"));
  AudioPlayer player(
      {{"output.alsa.device", "converted"}, {kSubwooferEnabled, "true"}});
  auto monitor = player.monitor();
  player.append(1, "tone://both");
  const auto deadline = std::chrono::steady_clock::now() + 5s;
  while (const auto state = monitor->waitStateUntil(deadline)) {
    if (state->error) {
      EXPECT_NE(state->error->message.find("cannot open 3 channels"),
                std::string::npos);
      return;
    }
  }
  FAIL() << "Expected a device channel-count error";
}
