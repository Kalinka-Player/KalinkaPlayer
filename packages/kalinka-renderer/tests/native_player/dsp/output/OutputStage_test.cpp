#include "AudioStreamSwitcher.h"
#include "dsp/fir/LiveFir.h"
#include "dsp/output/OutputStage.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <cmath>
#include <cstring>
#include <limits>
#include <mutex>
#include <numbers>
#include <random>
#include <string>
#include <thread>
#include <variant>
#include <vector>

namespace {
constexpr unsigned kRate = 48000;

/// Interleaved PCM of one format, read as a stream that can start again.
class PcmSource : public AudioGraphOutputNode {
public:
  /// @param decoded What a stage made the samples out of, if any.
  PcmSource(StreamAudioFormat format, std::vector<uint8_t> bytes,
            std::optional<StreamAudioFormat> decoded = std::nullopt,
            StreamId id = 1)
      : AudioGraphNode(id), format(format), bytes(std::move(bytes)),
        frameBytes(sampleSize(format.sampleFormat) * format.channels),
        decoded(decoded) {
    restart();
  }

  size_t read(void *data, size_t size) override {
    std::lock_guard lock(mutex);
    const size_t n =
        std::min(size, bytes.size() - at) / frameBytes * frameBytes;
    std::memcpy(data, bytes.data() + at, n);
    at += n;
    return n;
  }
  size_t waitForData(std::stop_token = std::stop_token(),
                     size_t size = 1) override {
    std::lock_guard lock(mutex);
    return std::min(size, bytes.size() - at);
  }
  size_t waitForDataFor(std::stop_token token, std::chrono::milliseconds,
                        size_t size) override {
    return waitForData(token, size);
  }
  size_t seekTo(size_t frame) override {
    std::lock_guard lock(mutex);
    at = std::min(frame * frameBytes, bytes.size());
    return frame;
  }
  std::optional<long> streamReadPosition() const override {
    std::lock_guard lock(mutex);
    return long(at / frameBytes);
  }

  void finish() { setState(StreamState(AudioGraphNodeState::FINISHED)); }
  void restart() {
    {
      std::lock_guard lock(mutex);
      at = 0;
    }
    setState({AudioGraphNodeState::STREAMING, 0,
              StreamInfo{.format = format,
                         .streamType = StreamType::FRAMES,
                         .streamSize = bytes.size() / frameBytes,
                         .decodedFormat = decoded}});
  }

private:
  const StreamAudioFormat format;
  const std::vector<uint8_t> bytes;
  const size_t frameBytes;
  const std::optional<StreamAudioFormat> decoded;
  mutable std::mutex mutex;
  size_t at = 0;
};

/// DSD64 as DsdContainer hands it to the stage for conversion.
const StreamAudioFormat kRawDsd{352800, 2, 1, DSD_RAW, 2822400};

StreamAudioFormat pcm(AudioSampleFormat format, unsigned channels = 2) {
  return {kRate, channels, unsigned(sampleBits(format)), format, 0};
}

std::vector<uint8_t> randomBytes(size_t count) {
  std::mt19937 random(1);
  std::vector<uint8_t> bytes(count);
  for (auto &byte : bytes)
    byte = uint8_t(random());
  return bytes;
}

template <class T> std::vector<uint8_t> asBytes(const std::vector<T> &values) {
  std::vector<uint8_t> bytes(values.size() * sizeof(T));
  std::memcpy(bytes.data(), values.data(), bytes.size());
  return bytes;
}

/// Everything @p stage gives, read @p chunk bytes at a time.
std::vector<uint8_t> readAll(OutputStage &stage, size_t chunk) {
  std::vector<uint8_t> out, buffer(chunk);
  while (const size_t n = stage.read(buffer.data(), chunk))
    out.insert(out.end(), buffer.begin(), buffer.begin() + long(n));
  return out;
}

template <class T>
std::vector<T> readSamples(OutputStage &stage, size_t count) {
  std::vector<T> out(count);
  out.resize(stage.read(out.data(), count * sizeof(T)) / sizeof(T));
  return out;
}

/// A device that keeps 24 bits of S32, at kRate, in stereo.
const std::vector<StreamAudioFormat> k24In32{{kRate, 2, 24, PCM32_LE, 0}};

struct Stage {
  Stage(StreamAudioFormat format, std::vector<uint8_t> bytes,
        std::vector<StreamAudioFormat> device = {},
        std::optional<StreamAudioFormat> decoded = std::nullopt)
      : source(std::make_shared<PcmSource>(format, std::move(bytes), decoded)),
        stage(std::make_shared<OutputStage>(std::move(device), 1)) {
    stage->connectTo(source);
  }
  std::shared_ptr<PcmSource> source;
  std::shared_ptr<OutputStage> stage;
};
} // namespace

TEST(OutputStage, AtUnityTheBytesAreUpstreams) {
  const auto bytes = randomBytes(4000 * 4);
  Stage s(pcm(PCM16_LE), bytes);
  EXPECT_EQ(readAll(*s.stage, 1000), bytes);
}

TEST(OutputStage, AtUnityAWiderContainerIsPresentedAndExact) {
  const auto bytes = randomBytes(4000 * 6);
  Stage s(pcm(PCM24_3LE), bytes, k24In32);
  const auto shown = s.stage->getState().streamInfo;
  ASSERT_TRUE(shown);
  EXPECT_EQ(shown->format.sampleFormat, PCM32_LE);
  EXPECT_EQ(shown->format.bitsPerSample, 24u) << "the source's bits stay";
  EXPECT_FALSE(shown->decodedFormat) << "widened exactly, still as decoded";
  std::vector<uint8_t> expected(4000 * 8);
  convertSampleFormat(bytes.data(), PCM24_3LE, 8000, expected.data(), PCM32_LE,
                      expected.size());
  EXPECT_EQ(readAll(*s.stage, 800), expected);
}

TEST(OutputStage, WaitsAndReadsCountInThePresentedFormat) {
  Stage s(pcm(PCM24_3LE), randomBytes(100 * 6), k24In32);
  EXPECT_EQ(s.stage->waitForData(std::stop_token(), 800), 800u);
  std::vector<uint8_t> buffer(400);
  EXPECT_EQ(s.stage->read(buffer.data(), 400), 400u);
  EXPECT_EQ(s.source->streamReadPosition(), 50);
}

TEST(OutputStage, SoftwareVolumeRampsOverTwentyFiveMillisecondsThenHolds) {
  constexpr int32_t kHalf = 1 << 30;
  Stage s(pcm(PCM32_LE), asBytes(std::vector<int32_t>(2 * 4000, kHalf)),
          k24In32);
  readSamples<int32_t>(*s.stage, 2 * 100);
  s.stage->setGain(0.5);
  const auto out = readSamples<int32_t>(*s.stage, 2 * 2400);
  ASSERT_EQ(out.size(), 2u * 2400);
  for (size_t i = 0; i < 2400; ++i) {
    const double gain = i < 1200 ? 1.0 - 0.5 * double(i + 1) / 1200.0 : 0.5;
    const double expected = 0.5 * gain * double(1 << 23);
    for (unsigned c = 0; c < 2; ++c)
      ASSERT_LE(std::abs(double(out[2 * i + c] / 256) - expected), 1.5)
          << "frame " << i;
  }
}

TEST(OutputStage, BackAtUnityTheBytesAreUpstreamsAgain) {
  const auto bytes = randomBytes(8000 * 4);
  Stage s(pcm(PCM16_LE), bytes);
  readSamples<int16_t>(*s.stage, 2 * 10);
  s.stage->setGain(0.5);
  readSamples<int16_t>(*s.stage, 2 * 2000);
  s.stage->setGain(1.0);
  readSamples<int16_t>(*s.stage, 2 * 1200);
  const auto rest = readAll(*s.stage, 1000);
  const size_t from = (10 + 2000 + 1200) * 4;
  EXPECT_EQ(rest,
            std::vector<uint8_t>(bytes.begin() + long(from), bytes.end()));
}

TEST(OutputStage, ASeekSettlesTheGainAtOnce) {
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 4000, 1 << 14)));
  readSamples<int16_t>(*s.stage, 2 * 100);
  s.stage->setGain(0.5);
  ASSERT_EQ(s.stage->seekTo(0), 0u);
  for (const int16_t v : readSamples<int16_t>(*s.stage, 2 * 10))
    EXPECT_LE(std::abs(v - (1 << 13)), 1);
}

TEST(OutputStage, OnceNothingPlaysTheNextSourceStartsAtTheGain) {
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 4000, 1 << 14)));
  readSamples<int16_t>(*s.stage, 2 * 100);
  s.source->finish();
  s.stage->setGain(0.5);
  s.source->restart();
  for (const int16_t v : readSamples<int16_t>(*s.stage, 2 * 10))
    EXPECT_LE(std::abs(v - (1 << 13)), 1);
}

TEST(OutputStage, ZeroGainIsDigitalSilence) {
  Stage s(pcm(PCM16_LE), randomBytes(1000 * 4));
  s.stage->setGain(0.0);
  const auto out = readAll(*s.stage, 1000);
  EXPECT_EQ(out.size(), 4000u);
  EXPECT_TRUE(std::ranges::all_of(out, [](uint8_t b) { return b == 0; }));
}

TEST(OutputStage, DsdPassesUntouchedAndRefusesAnyGainButUnity) {
  const auto bytes = randomBytes(1000 * 2);
  const StreamAudioFormat dsd{352800, 2, 1, DSD_U8, 2822400};
  Stage s(dsd, bytes, k24In32);
  EXPECT_EQ(s.stage->getState().streamInfo->format.sampleFormat, DSD_U8);
  std::vector<uint8_t> half(1000);
  ASSERT_EQ(s.stage->read(half.data(), half.size()), half.size());
  EXPECT_TRUE(std::equal(half.begin(), half.end(), bytes.begin()));
  s.stage->setGain(0.5);
  EXPECT_THROW(s.stage->read(half.data(), half.size()), std::runtime_error);
}

TEST(OutputStage, TheDsdGainRaisesOnlyDsdConvertedToPcm) {
  const auto quarter = asBytes(std::vector<double>(2 * 1000, 0.25));
  const auto level = [&](bool fromDsd) {
    Stage s(pcm(PCM_FLOAT64_LE), quarter, k24In32,
            fromDsd ? std::optional(kRawDsd) : std::nullopt);
    s.stage->setDsdGain(2.0);
    return readSamples<int32_t>(*s.stage, 2 * 1000);
  };
  for (const int32_t v : level(true))
    ASSERT_LE(std::abs(double(v / 256) - double(1 << 22)), 1.5);
  for (const int32_t v : level(false))
    ASSERT_LE(std::abs(double(v / 256) - double(1 << 21)), 1.5);
}

TEST(OutputStage, ADsdGainChangeRampsAsTheVolumeDoes) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * 4000, 0.5)),
          k24In32, kRawDsd);
  readSamples<int32_t>(*s.stage, 2 * 100);
  s.stage->setDsdGain(0.5);
  const auto out = readSamples<int32_t>(*s.stage, 2 * 2400);
  ASSERT_EQ(out.size(), 2u * 2400);
  for (size_t i = 0; i < 2400; ++i) {
    const double gain = i < 1200 ? 1.0 - 0.5 * double(i + 1) / 1200.0 : 0.5;
    const double expected = 0.5 * gain * double(1 << 23);
    for (unsigned c = 0; c < 2; ++c)
      ASSERT_LE(std::abs(double(out[2 * i + c] / 256) - expected), 1.5)
          << "frame " << i;
  }
}

TEST(OutputStage, TheDsdGainMultipliesTheVolume) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * 1000, 0.25)),
          k24In32, kRawDsd);
  s.stage->setGain(0.5);
  s.stage->setDsdGain(4.0);
  for (const int32_t v : readSamples<int32_t>(*s.stage, 2 * 1000))
    ASSERT_LE(std::abs(double(v / 256) - double(1 << 22)), 1.5);
}

namespace {
/// What @p stage says it does, each step marked 1:1 or ~ (altered).
std::vector<std::string> trace(const OutputStage &stage,
                               const StreamAudioFormat &decoded,
                               const StreamAudioFormat &source,
                               const StreamAudioFormat &output,
                               bool firDry = false,
                               bool softwareVolume = false,
                               std::optional<StreamId> stream = {}) {
  std::vector<std::string> steps;
  for (const auto &step : stage.describe(decoded, source, output, firDry,
                                         softwareVolume, stream))
    steps.push_back(std::string(step.bitPerfect ? "1:1 " : "~ ") + step.kind +
                    ": " + step.summary);
  return steps;
}

using Steps = std::vector<std::string>;
} // namespace

TEST(OutputStage, ItTracesEveryConversionAndMarksWhatKeepsTheBits) {
  OutputStage stage(k24In32, 1);
  const StreamAudioFormat converted{176400, 2, 64, PCM_FLOAT64_LE, 0};
  const StreamAudioFormat s32{176400, 2, 24, PCM32_LE, 0};
  stage.setDsdGain(std::pow(10.0, 2.8 / 20));
  EXPECT_EQ(trace(stage, kRawDsd, converted, s32),
            (Steps{"~ dsd_gain: +2.8 dB", "~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}));
  EXPECT_EQ(trace(stage, kRawDsd, converted, converted),
            Steps{"~ dsd_gain: +2.8 dB"})
      << "a device that takes the float as it is";
  EXPECT_EQ(trace(stage, converted, converted, s32),
            (Steps{"~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}))
      << "float PCM, raised by no DSD gain";
  EXPECT_TRUE(trace(stage, pcm(PCM16_LE), pcm(PCM16_LE), pcm(PCM16_LE)).empty())
      << "upstream's very bytes";
  EXPECT_EQ(trace(stage, pcm(PCM16_LE), pcm(PCM16_LE), pcm(PCM32_LE)),
            Steps{"1:1 zero_padding: 16-bit into 32-bit"});
  EXPECT_EQ(trace(stage, pcm(PCM24_3LE), pcm(PCM24_3LE), pcm(PCM24_LE)),
            Steps{"1:1 repack: 24-bit, 3 bytes to 4"});
  EXPECT_EQ(trace(stage, pcm(PCM16_LE), pcm(PCM16_LE), pcm(PCM_FLOAT32_LE)),
            (Steps{"1:1 float: From 16-bit integer",
                   "~ float: The DAC takes float, not 16-bit integers"}));
  EXPECT_EQ(trace(stage, converted, converted, pcm(PCM_FLOAT32_LE)),
            Steps{"~ float: From 64-bit float"});
  stage.setDsdGain(1.0);
  EXPECT_EQ(trace(stage, kRawDsd, converted, s32),
            (Steps{"~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}))
      << "no gain at 0 dB";
  auto profile = std::make_shared<peq::Profile>();
  profile->name = "Room";
  profile->right.push_back({peq::Type::Peak, 500, 3.5, 1});
  stage.setRoomEq({profile, std::nullopt});
  const auto mono = pcm(PCM16_LE, 1);
  EXPECT_EQ(trace(stage, mono, mono, pcm(PCM32_LE)),
            (Steps{"~ channels: Each sample copied to left and right",
                   "1:1 float: From 16-bit integer", "~ peq: Room",
                   "~ preamp: -3.50 dB", "~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}));
  EXPECT_TRUE(trace(stage, kRawDsd, kRawDsd, kRawDsd).empty());
  stage.setRoomEq({});
  EXPECT_EQ(trace(stage, mono, mono, pcm(PCM32_LE)),
            (Steps{"~ channels: Each sample copied to left and right",
                   "1:1 zero_padding: 16-bit into 32-bit"}));
}

TEST(OutputStage, FloatThatNoFilterTouchedGoesBackToTheDecodedIntegers) {
  OutputStage stage(k24In32, 1);
  const auto dry = pcm(PCM_FLOAT64_LE);
  auto padded = pcm(PCM32_LE);
  padded.bitsPerSample = 24;
  EXPECT_EQ(trace(stage, pcm(PCM16_LE), dry, pcm(PCM24_LE), true),
            Steps{"1:1 integer: 16-bit samples unchanged in 24-bit output"});
  EXPECT_EQ(trace(stage, pcm(PCM16_LE), dry, padded, true),
            Steps{"1:1 integer: 16-bit samples unchanged in 32-bit slots"});
  EXPECT_EQ(trace(stage, pcm(PCM24_LE), dry, pcm(PCM16_LE), true),
            (Steps{"~ dither: TPDF at 16 bits",
                   "~ integer: 64-bit float rounded to 16-bit"}))
      << "fewer bits than were decoded";
  EXPECT_EQ(trace(stage, pcm(PCM16_LE), dry, padded),
            (Steps{"~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}))
      << "a filter's float";
}

TEST(OutputStage, TheSoftwareVolumeIsAStepThatKeepsTheBitsOnlyAtFull) {
  OutputStage stage(k24In32, 1);
  const auto cd = pcm(PCM16_LE);
  EXPECT_EQ(trace(stage, cd, cd, pcm(PCM32_LE), false, true),
            (Steps{"1:1 volume: At full: samples untouched",
                   "1:1 zero_padding: 16-bit into 32-bit"}));
  stage.setGain(0.5);
  EXPECT_EQ(trace(stage, cd, cd, pcm(PCM32_LE), false, true),
            (Steps{"1:1 float: From 16-bit integer",
                   "~ volume: Below full: samples scaled",
                   "~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}));
  EXPECT_EQ(trace(stage, cd, cd, pcm(PCM32_LE)),
            (Steps{"1:1 float: From 16-bit integer",
                   "~ dither: TPDF at 24 bits",
                   "~ integer: 64-bit float rounded to 24-bit, zero-padded to "
                   "32-bit"}))
      << "a gain set elsewhere still computes";
}

TEST(OutputStage, IntegersThatDoNotComeBackExactlyAreReportedOncePerSource) {
  const auto dry = pcm(PCM_FLOAT64_LE);
  const auto cd = pcm(PCM16_LE);
  Stage exact(dry, asBytes(std::vector<double>{.25, -.5, 1. / 32768, -1.}), {},
              cd);
  EXPECT_EQ(readSamples<int16_t>(*exact.stage, 4),
            (std::vector<int16_t>{8192, -16384, 1, -32768}));
  EXPECT_EQ(trace(*exact.stage, cd, dry, cd, true, false, 1),
            Steps{"1:1 integer: 16-bit, every sample restored exactly"});

  Stage inexact(dry, asBytes(std::vector<double>{.25, 1. / 65536}), {}, cd);
  auto events = std::make_shared<PlaybackEvents>();
  inexact.stage->reportTo(events);
  readAll(*inexact.stage, 4);
  const auto posted = events->take(std::stop_token());
  ASSERT_EQ(posted.size(), 1u);
  EXPECT_TRUE(std::holds_alternative<Unrestored>(posted[0].kind));
  EXPECT_EQ(trace(*inexact.stage, cd, dry, cd, true, false, 1),
            Steps{"~ integer: 16-bit, dithered where a sample was not restored "
                  "exactly"});
  inexact.source->restart();
  EXPECT_EQ(trace(*inexact.stage, cd, dry, cd, true, false, 1).front().substr(0, 1), "~")
      << "the same source, read again";
}

TEST(OutputStage, FloatNoFilterTouchedGoesBackToTheDecodedFloat) {
  OutputStage stage({}, 1);
  const auto single = pcm(PCM_FLOAT32_LE);
  EXPECT_EQ(trace(stage, single, pcm(PCM_FLOAT64_LE), single, true),
            Steps{"1:1 float: Every sample restored exactly"});
  EXPECT_EQ(trace(stage, single, pcm(PCM_FLOAT64_LE), single),
            Steps{"~ float: From 64-bit float"})
      << "a filter's float";
}

TEST(OutputStage, ARoomCorrectionChangeForgetsSamplesThatDidNotRestore) {
  const auto dry = pcm(PCM_FLOAT64_LE);
  const auto cd = pcm(PCM16_LE);
  Stage s(dry, asBytes(std::vector<double>{.25, 1. / 65536}), {}, cd);
  readAll(*s.stage, 4);
  ASSERT_EQ(trace(*s.stage, cd, dry, cd, true, false, 1).front().substr(0, 1), "~");
  s.stage->setRoomEq({});
  EXPECT_EQ(trace(*s.stage, cd, dry, cd, true, false, 1),
            Steps{"1:1 integer: 16-bit, every sample restored exactly"})
      << "what failed was a filter's";
}

TEST(OutputStage, AFilteredUpstreamIsNotCountedAgainstTheRestore) {
  const auto dry = pcm(PCM_FLOAT64_LE);
  const auto cd = pcm(PCM16_LE);
  Stage s(dry, asBytes(std::vector<double>{.25, 1. / 65536}), {}, cd);
  s.stage->reportTo(std::make_shared<PlaybackEvents>(), {}, [] { return false; });
  readAll(*s.stage, 4);
  EXPECT_EQ(trace(*s.stage, cd, dry, cd, true),
            Steps{"1:1 integer: 16-bit, every sample restored exactly"});
}

TEST(OutputStage, EachStreamAnswersForItsOwnRestores) {
  const auto dry = pcm(PCM_FLOAT64_LE);
  const auto cd = pcm(PCM16_LE);
  auto switcher = std::make_shared<AudioStreamSwitcher>();
  OutputStage stage({}, 1);
  stage.connectTo(switcher);
  auto inexact = std::make_shared<PcmSource>(
      dry, asBytes(std::vector<double>{.25, 1. / 65536}), cd, 1);
  auto exact =
      std::make_shared<PcmSource>(dry, asBytes(std::vector<double>{.25, .5}),
                                  cd, 2);
  switcher->connectTo(inexact);
  switcher->connectTo(exact);
  stage.acceptSourceChange();
  readAll(stage, 4);
  inexact->finish();
  stage.acceptSourceChange();
  readAll(stage, 4);
  EXPECT_EQ(trace(stage, cd, dry, cd, true, false, 1).front().substr(0, 1), "~")
      << "still heard while the next is read";
  EXPECT_EQ(trace(stage, cd, dry, cd, true, false, 2).front().substr(0, 1),
            "1");
}

TEST(OutputStage, ClippingIsPostedWithTheCountSinceTheSourceBegan) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * 4000, 2.0)),
          k24In32);
  const auto events = std::make_shared<PlaybackEvents>();
  s.stage->reportTo(events);
  readSamples<int32_t>(*s.stage, 2 * 1000);
  EXPECT_EQ(events->take({}),
            (std::vector<PlaybackEvent>{{StreamId(1), Clipping{2000}}}));
  readSamples<int32_t>(*s.stage, 2 * 500);
  readSamples<int32_t>(*s.stage, 2 * 500);
  EXPECT_EQ(events->take({}),
            (std::vector<PlaybackEvent>{{StreamId(1), Clipping{4000}}}))
      << "the latest of a run";

  s.stage->acceptSourceChange();
  readSamples<int32_t>(*s.stage, 2 * 500);
  EXPECT_EQ(events->take({}),
            (std::vector<PlaybackEvent>{{StreamId(1), Clipping{1000}}}))
      << "counted from the next source's start";
  EXPECT_EQ(s.stage->clippedSamples(), 5000u) << "the total runs on";
}

TEST(OutputStage, RoomCorrectionChangesClearClippingWithoutAnotherRead) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(18000, 1.5)),
          k24In32);
  const auto events = std::make_shared<PlaybackEvents>();
  s.stage->reportTo(events);
  auto expectCount = [&](uint64_t count) {
    EXPECT_EQ(events->take({}),
              (std::vector<PlaybackEvent>{{1, Clipping{count}}}));
  };
  readSamples<int32_t>(*s.stage, 1000);
  expectCount(1000);
  // May be a bypass or FIR change that leaves the effective PEQ plan dry.
  s.stage->setRoomEq({});
  expectCount(0);
  readSamples<int32_t>(*s.stage, 48);
  expectCount(48);
  s.stage->setRoomEq({nullptr, -12.});
  expectCount(0);
  readSamples<int32_t>(*s.stage, 3000); // Old gain still clips during the ramp.
  EXPECT_GT(s.stage->clippedSamples(), 1048u);
  s.stage->setRoomEq({});
  readSamples<int32_t>(*s.stage, 2 * (1200 + 17));
  expectCount(34); // Only samples at the new gain.
}

TEST(OutputStage, NothingIsPostedWhileNothingClips) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * 4000, 0.5)),
          k24In32);
  const auto events = std::make_shared<PlaybackEvents>();
  s.stage->reportTo(events);
  readAll(*s.stage, 4000);
  std::stop_source stop;
  std::jthread stopper([&stop] {
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    stop.request_stop();
  });
  EXPECT_TRUE(events->take(stop.get_token()).empty());
}

TEST(OutputStage, ClampedSamplesAreCounted) {
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 20000, 32767)));
  s.stage->setGain(0.99999);
  readAll(*s.stage, 4000);
  EXPECT_GT(s.stage->clippedSamples(), 0u);
}

TEST(OutputStage, FloatOntoAnIntegerDeviceIsQuantisedAtUnityToo) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * 1000, 0.5)),
          k24In32);
  const auto info = s.stage->getState().streamInfo;
  const auto shown = info->format;
  EXPECT_EQ(shown.sampleFormat, PCM32_LE);
  EXPECT_EQ(shown.bitsPerSample, 24u) << "the bits it is dithered at";
  ASSERT_TRUE(info->decodedFormat);
  EXPECT_EQ(info->decodedFormat->sampleFormat, PCM_FLOAT64_LE);
  for (const int32_t v : readSamples<int32_t>(*s.stage, 2 * 1000)) {
    EXPECT_LE(std::abs(double(v / 256) - double(1 << 22)), 1.5);
    EXPECT_EQ(v % 256, 0) << "24 bits at the top of the container";
  }
}

TEST(OutputStage, MonoReachesBothSpeakersExactlyAndKeepsItsDecodedFormat) {
  const auto bytes = randomBytes(203 * 2);
  for (const auto out : {PCM16_LE, PCM32_LE}) {
    const auto width = sampleSize(out);
    Stage s(pcm(PCM16_LE, 1), bytes, {pcm(out)});
    const auto shown = s.stage->getState().streamInfo;
    ASSERT_TRUE(shown);
    EXPECT_EQ(shown->format.channels, 2u);
    EXPECT_EQ(shown->format.sampleFormat, out);
    ASSERT_TRUE(shown->decodedFormat);
    EXPECT_EQ(shown->decodedFormat->channels, 1u);
    EXPECT_EQ(s.stage->waitForData({}, 204 * width * 2), 203 * width * 2);
    std::vector<uint8_t> mono(203 * width), stereo;
    convertSampleFormat(bytes.data(), PCM16_LE, 203, mono.data(), out,
                        mono.size());
    for (size_t i = 0; i < mono.size(); i += width)
      for (unsigned c = 0; c < 2; ++c)
        stereo.insert(stereo.end(), mono.begin() + i, mono.begin() + i + width);
    EXPECT_EQ(readAll(*s.stage, 17 * width * 2 + 1), stereo);
  }
}

TEST(OutputStage, IndependentSpeakerCorrectionAppliesToMonoDuringPlayback) {
  std::vector<double> mono(2000), stereo;
  for (size_t i = 0; i < mono.size(); ++i) {
    mono[i] = 0.25 * std::sin(2 * std::numbers::pi * 500 * i / kRate);
    stereo.insert(stereo.end(), 2, mono[i]);
  }
  Stage a(pcm(PCM_FLOAT64_LE, 1), asBytes(mono));
  Stage b(pcm(PCM_FLOAT64_LE), asBytes(stereo));
  EXPECT_EQ(readSamples<double>(*a.stage, 200),
            readSamples<double>(*b.stage, 200));
  auto profile = std::make_shared<peq::Profile>();
  profile->right.push_back({peq::Type::Peak, 500, -12, 1});
  a.stage->setRoomEq({profile, 0});
  b.stage->setRoomEq({profile, 0});
  auto corrected = readSamples<double>(*a.stage, 2000);
  ASSERT_EQ(corrected, readSamples<double>(*b.stage, 2000));
  EXPECT_GT(std::abs(corrected[1998] - corrected[1999]), 0.05);
  a.stage->setRoomEq({});
  readSamples<double>(*a.stage, 2 * (480 - 1));
  const auto firstDry = 2 * (100 + 1000 + 480 - 1);
  EXPECT_EQ(
      readAll(*a.stage, 400),
      asBytes(std::vector<double>(stereo.begin() + firstDry, stereo.end())));
}

namespace {
// 10 ms at kRate.
constexpr size_t kFadeFrames = 480;
} // namespace

TEST(OutputStage, AFadeOutFallsToSilenceOverTenMillisecondsThenReadsSilence) {
  constexpr int32_t kHalf = 1 << 30;
  Stage s(pcm(PCM32_LE), asBytes(std::vector<int32_t>(2 * 4000, kHalf)),
          k24In32);
  readSamples<int32_t>(*s.stage, 2 * 100);
  s.stage->fadeOut();
  const auto faded = readSamples<int32_t>(*s.stage, 2 * kFadeFrames);
  ASSERT_EQ(faded.size(), 2 * kFadeFrames);
  for (size_t i = 0; i < kFadeFrames; ++i) {
    const double gain = 1.0 - double(i + 1) / double(kFadeFrames);
    ASSERT_LE(std::abs(double(faded[2 * i] / 256) - gain * double(1 << 22)),
              1.5)
        << "frame " << i;
  }
  for (const int32_t v : readSamples<int32_t>(*s.stage, 2 * 100))
    ASSERT_EQ(v, 0) << "digital silence once faded out";
  EXPECT_EQ(s.source->streamReadPosition(), 100 + long(kFadeFrames) + 100)
      << "a fade reads the frames it fades, and no others";
}

TEST(OutputStage, AFadeInRisesFromSilenceThenTheBytesAreUpstreamsAgain) {
  const auto bytes = randomBytes(4000 * 4);
  Stage s(pcm(PCM16_LE), bytes);
  s.stage->settle(0.0);
  s.stage->fadeIn();
  const auto faded = readSamples<int16_t>(*s.stage, 2 * kFadeFrames);
  std::vector<int16_t> source(2 * kFadeFrames);
  std::memcpy(source.data(), bytes.data(), source.size() * 2);
  for (size_t i = 0; i < kFadeFrames; ++i) {
    const double gain = double(i + 1) / double(kFadeFrames);
    ASSERT_LE(std::abs(double(faded[2 * i]) - gain * source[2 * i]), 1.5)
        << "frame " << i;
  }
  EXPECT_EQ(
      readAll(*s.stage, 1000),
      std::vector<uint8_t>(bytes.begin() + long(kFadeFrames * 4), bytes.end()));
}

TEST(OutputStage, AFadeMultipliesTheVolume) {
  constexpr int16_t kLevel = 1 << 14;
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 4000, kLevel)));
  s.stage->setGain(0.5);
  readSamples<int16_t>(*s.stage, 2 * 10);
  s.stage->fadeOut();
  const auto faded = readSamples<int16_t>(*s.stage, 2 * kFadeFrames);
  for (size_t i = 0; i < kFadeFrames; ++i) {
    const double gain = 0.5 * (1.0 - double(i + 1) / double(kFadeFrames));
    ASSERT_LE(std::abs(double(faded[2 * i]) - gain * kLevel), 1.5)
        << "frame " << i;
  }
}

TEST(OutputStage, AFadeInMidFadeOutTurnsBackFromTheLevelReached) {
  constexpr int16_t kLevel = 1 << 14;
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 4000, kLevel)));
  readSamples<int16_t>(*s.stage, 2 * 10);
  s.stage->fadeOut();
  readSamples<int16_t>(*s.stage, 2 * kFadeFrames / 2);
  s.stage->fadeIn();
  const auto back = readSamples<int16_t>(*s.stage, 2 * kFadeFrames);
  for (size_t i = 0; i < kFadeFrames; ++i) {
    const double gain = 0.5 + 0.5 * double(i + 1) / double(kFadeFrames);
    ASSERT_LE(std::abs(double(back[2 * i]) - gain * kLevel), 1.5)
        << "frame " << i;
  }
}

TEST(OutputStage, IsSilentOnlyOnceAFadeOutHasRunItsCourse) {
  constexpr int16_t kLevel = 1 << 14;
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(2 * 4000, kLevel)));
  EXPECT_FALSE(s.stage->silent());
  readSamples<int16_t>(*s.stage, 2 * 10);
  s.stage->fadeOut();
  EXPECT_FALSE(s.stage->silent()) << "the fade is still to be read";
  readSamples<int16_t>(*s.stage, 2 * kFadeFrames / 2);
  EXPECT_FALSE(s.stage->silent()) << "halfway down";
  readSamples<int16_t>(*s.stage, 2 * kFadeFrames / 2);
  EXPECT_TRUE(s.stage->silent());
  s.stage->fadeIn();
  EXPECT_FALSE(s.stage->silent());
  s.stage->fadeOut();
  EXPECT_TRUE(s.stage->silent()) << "the fade in read nothing";
  s.stage->settle(1.0);
  EXPECT_FALSE(s.stage->silent());
  s.stage->settle(0.0);
  EXPECT_TRUE(s.stage->silent());
  s.stage->fadeIn();
  EXPECT_FALSE(s.stage->silent());
}

TEST(OutputStage, DsdIsNotFaded) {
  const auto bytes = randomBytes(1000 * 2);
  Stage s({352800, 2, 1, DSD_U8, 2822400}, bytes, k24In32);
  s.stage->fadeOut();
  EXPECT_EQ(readAll(*s.stage, 500), bytes);
}

namespace {
peq::Settings peakEq() {
  auto profile = std::make_shared<peq::Profile>();
  profile->shared.push_back({peq::Type::Peak, 500, 6, 1});
  return {profile, 0};
}

std::vector<double> joinedTail(unsigned firstChannels,
                               std::optional<StreamId> cut,
                               StreamId nextId = 2) {
  auto switcher = std::make_shared<AudioStreamSwitcher>();
  auto first = std::make_shared<PcmSource>(
      pcm(PCM_FLOAT64_LE, firstChannels),
      asBytes(std::vector<double>(2 * firstChannels, 0.5)));
  auto second = std::make_shared<PcmSource>(pcm(PCM_FLOAT64_LE),
                                            asBytes(std::vector<double>(128)),
                                            std::nullopt, nextId);
  OutputStage stage({}, 1);
  stage.setRoomEq(peakEq());
  stage.connectTo(switcher);
  switcher->connectTo(first);
  switcher->connectTo(second);
  stage.acceptSourceChange();
  EXPECT_EQ(readSamples<double>(stage, 2).size(), 2u);
  if (cut)
    stage.discardRoomEq(*cut);
  // The puller may still read the outgoing track between cut and disconnect.
  EXPECT_EQ(readSamples<double>(stage, 2).size(), 2u);
  if (cut == 1)
    switcher->disconnect(first);
  else
    first->finish();
  stage.acceptSourceChange();
  return readSamples<double>(stage, 128);
}
} // namespace

TEST(OutputStage, GaplessMonoToStereoKeepsBothExpandedChannelHistories) {
  const auto natural = joinedTail(2, std::nullopt);
  ASSERT_EQ(natural.size(), 128u);
  EXPECT_GT(std::abs(natural.front()), 0.01);
  EXPECT_EQ(joinedTail(1, std::nullopt), natural);
  EXPECT_EQ(joinedTail(2, 3), natural);
}

TEST(OutputStage, ExplicitCutClearsHistoryAfterTheFinalOutgoingRead) {
  EXPECT_EQ(joinedTail(2, 1), std::vector<double>(128));
  EXPECT_EQ(joinedTail(2, 1, 1), std::vector<double>(128));
}

TEST(OutputStage, BadFloatSamplesAreSilentAtTheFilterInput) {
  const auto check = []<class T>(AudioSampleFormat format) {
    std::vector<T> samples(256, T(0.125)), clean = samples;
    samples[4] = std::numeric_limits<T>::quiet_NaN();
    samples[6] = std::numeric_limits<T>::infinity();
    samples[8] = -std::numeric_limits<T>::infinity();
    clean[4] = clean[6] = clean[8] = 0;
    Stage actual(pcm(format), asBytes(samples)),
        expected(pcm(format), asBytes(clean));
    actual.stage->setRoomEq(peakEq());
    expected.stage->setRoomEq(peakEq());
    EXPECT_EQ(readAll(*actual.stage, 16 * sizeof(T)),
              readAll(*expected.stage, 16 * sizeof(T)));
  };
  check.operator()<float>(PCM_FLOAT32_LE);
  check.operator()<double>(PCM_FLOAT64_LE);
}

TEST(OutputStage, DevicePrecisionStaysAtTheQuantiserWidthAcrossLiveEqChanges) {
  Stage s(pcm(PCM16_LE), asBytes(std::vector<int16_t>(4096, 8192)), k24In32);
  const auto check = [&] {
    auto info = s.stage->getState().streamInfo;
    ASSERT_TRUE(info && info->decodedFormat);
    EXPECT_EQ(info->decodedFormat->bitsPerSample, 16u);
    EXPECT_EQ(info->format.bitsPerSample, 24u);
    EXPECT_EQ(info->format.sampleFormat, PCM32_LE);
  };
  check();
  auto dry = readSamples<int32_t>(*s.stage, 64);
  EXPECT_TRUE(
      std::ranges::all_of(dry, [](auto v) { return (v & 0xffff) == 0; }));
  s.stage->setRoomEq(peakEq());
  auto wet = readSamples<int32_t>(*s.stage, 1024);
  EXPECT_TRUE(std::ranges::all_of(wet, [](auto v) { return (v & 0xff) == 0; }));
  EXPECT_TRUE(
      std::ranges::any_of(wet, [](auto v) { return (v & 0xffff) != 0; }));
  check();
  s.stage->setRoomEq({});
  readSamples<int32_t>(*s.stage, 1024);
  check();
}

TEST(OutputStage, RoomEqCrossfadesToDryAndThenPassesEveryByte) {
  const auto bytes = randomBytes(4096 * 4);
  Stage s(pcm(PCM16_LE), bytes);
  auto profile = std::make_shared<peq::Profile>();
  profile->shared.push_back({peq::Type::Peak, 110, -9, 3});
  s.stage->setRoomEq({profile, 0});
  auto wet = readSamples<int16_t>(*s.stage, 2 * 500);
  EXPECT_NE(asBytes(wet),
            std::vector<uint8_t>(bytes.begin(), bytes.begin() + 2000));
  s.stage->setRoomEq({});
  readSamples<int16_t>(*s.stage, 2 * (480 - 1));
  auto rest = readAll(*s.stage, 732);
  EXPECT_EQ(rest, std::vector<uint8_t>(bytes.begin() + 4 * (500 + 480 - 1),
                                       bytes.end()));
}

TEST(OutputStage, ProfileSwitchBlendsIndependentChannelResponses) {
  std::vector<double> tone(2 * 3000);
  for (size_t i = 0; i < tone.size(); ++i)
    tone[i] = 0.5 * std::sin(2 * std::numbers::pi * 1000 * (i / 2) / kRate);
  const auto make = [](double left, double right) {
    auto p = std::make_shared<peq::Profile>();
    p->left.push_back({peq::Type::Peak, 1000, left, 1});
    p->right.push_back({peq::Type::Peak, 1000, right, 1});
    return peq::Settings{p, 0};
  };
  Stage switching(pcm(PCM_FLOAT64_LE), asBytes(tone));
  Stage old(pcm(PCM_FLOAT64_LE), asBytes(tone));
  Stage fresh(pcm(PCM_FLOAT64_LE), asBytes(tone));
  for (auto *s : {&switching, &old}) {
    s->stage->setRoomEq(make(6, -6));
    readSamples<double>(*s->stage, 2000);
  }
  fresh.stage->seekTo(1000);
  fresh.stage->setRoomEq(make(-3, 4));
  switching.stage->setRoomEq(make(-3, 4));
  const auto a = readSamples<double>(*old.stage, 1000);
  const auto b = readSamples<double>(*fresh.stage, 1000);
  const auto mixed = readSamples<double>(*switching.stage, 1000);
  ASSERT_EQ(mixed.size(), 1000u);
  for (size_t i = 0; i < mixed.size(); ++i)
    EXPECT_NEAR(mixed[i],
                std::lerp(a[i], b[i], std::min(1.0, double(i / 2 + 1) / 480)),
                1e-13);
}

TEST(OutputStage, LivePreampKeepsFilterHistoryAndRestoresAutomaticHeadroom) {
  constexpr size_t rampFrames = kRate / 40;
  std::vector<double> input(6 * rampFrames);
  for (size_t i = 0; i < input.size(); ++i)
    input[i] = 0.3 * std::sin(0.03 * double(i / 2));
  const auto source = pcm(PCM_FLOAT64_LE);
  Stage adjusted(source, asBytes(input)), reference(source, asBytes(input));
  const auto settings = peakEq();
  for (auto *s : {&adjusted, &reference}) {
    s->stage->setRoomEq(settings);
    readSamples<double>(*s->stage, 2 * rampFrames);
  }
  double previous = 1;
  for (const auto db : {std::optional<double>{-3.5}, std::optional<double>{}}) {
    adjusted.stage->setRoomEq({settings.profile, db});
    const auto wet = readSamples<double>(*adjusted.stage, 2 * rampFrames);
    const auto unity = readSamples<double>(*reference.stage, 2 * rampFrames);
    ASSERT_EQ(wet.size(), 2 * rampFrames);
    ASSERT_EQ(unity.size(), wet.size());
    const double target = std::pow(10.0, db.value_or(-6) / 20);
    for (size_t i = 0; i < wet.size(); ++i) {
      const double progress = double(i / 2 + 1) / rampFrames;
      ASSERT_NEAR(wet[i], unity[i] * std::lerp(previous, target, progress),
                  1e-13);
    }
    previous = target;
  }
  const auto steps = adjusted.stage->describe(source, source, source);
  auto preamp =
      std::ranges::find(steps, signal_step::kPreamp, &SignalStep::kind);
  ASSERT_NE(preamp, steps.end());
  EXPECT_EQ(preamp->summary, "-6.00 dB");
}

TEST(OutputStage,
     KeepingAProfileAcrossRateChangesRechecksItsFiltersAndHeadroom) {
  auto profile = std::make_shared<peq::Profile>();
  profile->shared.push_back({peq::Type::Peak, 20000, 6, 1});
  auto switcher = std::make_shared<AudioStreamSwitcher>();
  OutputStage stage({}, 1);
  stage.connectTo(switcher);
  stage.setRoomEq({profile, std::nullopt});
  auto format = pcm(PCM_FLOAT64_LE);
  const auto bytes = asBytes(std::vector<double>(2, 0.25));
  auto first = std::make_shared<PcmSource>(format, bytes);
  auto lowRate = format;
  lowRate.sampleRate = 32000;
  auto second = std::make_shared<PcmSource>(lowRate, bytes, std::nullopt, 2);
  auto third = std::make_shared<PcmSource>(format, bytes, std::nullopt, 3);
  for (const auto &source : {first, second, third})
    switcher->connectTo(source);
  stage.acceptSourceChange();
  const auto filtered = stage.describe(format, format, format);
  ASSERT_EQ(filtered.size(), 2u);
  EXPECT_EQ(filtered[1].summary, "-6.00 dB");
  first->finish();
  stage.acceptSourceChange();
  EXPECT_TRUE(stage.describe(lowRate, lowRate, lowRate).empty());
  stage.setRoomEq({profile, -2});
  const auto gainOnly = stage.describe(lowRate, lowRate, lowRate);
  ASSERT_EQ(gainOnly.size(), 1u);
  EXPECT_EQ(gainOnly.front().summary, "-2.00 dB");
  stage.setRoomEq({profile, std::nullopt});
  second->finish();
  stage.acceptSourceChange();
  EXPECT_EQ(stage.describe(format, format, format), filtered);
}

TEST(OutputStage, AutomaticPreampProtectsFirPeaksWhenPeqIsOff) {
  // This three-tap filter attenuates every sinusoid, but maps [-.98, .98, .98]
  // to 1.225 on the right channel. The left channel needs no headroom.
  auto fir = std::make_shared<FirFilterBank>();
  fir->add({kRate, {std::vector{.5}, std::vector{.5, .5, -.25}}});
  const auto format = pcm(PCM_FLOAT64_LE);
  LiveFir live;
  live.select(fir);
  const auto lag = live.start(format);
  std::vector<std::array<double, 2>> input(lag + 16), filtered(input.size());
  input[0] = {-.98, -.98};
  input[1] = input[2] = {.98, .98};
  live.process(reinterpret_cast<uint8_t *>(input.data()),
               reinterpret_cast<uint8_t *>(filtered.data()), input.size());
  ASSERT_NEAR(filtered[lag + 2][1], 1.225, 1e-12);
  const auto play = [&](std::optional<double> gain) {
    Stage s(format, asBytes(filtered), k24In32);
    s.stage->setRoomEq({nullptr, gain}, fir);
    readAll(*s.stage, 512);
    return s.stage->clippedSamples();
  };
  EXPECT_GT(play(0.), 0u);
  EXPECT_EQ(play(-6.), 0u);
  EXPECT_EQ(play(std::nullopt), 0u);
  Stage s(format, asBytes(filtered));
  s.stage->setRoomEq({peakEq().profile, std::nullopt}, fir);
  auto path = s.stage->describe(format, format, format);
  ASSERT_EQ(path.size(), 2u);
  EXPECT_EQ(path.back().summary, "-7.94 dB");
}

TEST(OutputStage, ManualBoostAmplifiesQuietSamplesAndClipsBothPolarities) {
  const auto format = pcm(PCM_FLOAT64_LE);
  Stage s(format, asBytes(std::vector<double>{.01, -.01, .5, -.5}), k24In32);
  s.stage->setRoomEq({nullptr, 30.});
  const auto samples = readSamples<int32_t>(*s.stage, 4);
  ASSERT_EQ(samples.size(), 4u);
  const double expected = .01 * std::pow(10., 30. / 20) * 2147483648.;
  EXPECT_NEAR(samples[0], expected, 512.);
  EXPECT_NEAR(samples[1], -expected, 512.);
  EXPECT_EQ(samples[2], 0x7fffff00);
  EXPECT_EQ(samples[3], INT32_MIN);
  EXPECT_EQ(s.stage->clippedSamples(), 2u);
}

TEST(OutputStage, FractionalPreampRampsThroughTheExistingGainStage) {
  Stage s(pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(4000, 0.5)));
  readSamples<double>(*s.stage, 200);
  s.stage->setRoomEq({nullptr, -3.5});
  const auto out = readSamples<double>(*s.stage, 2600);
  const double target = std::pow(10.0, -3.5 / 20);
  for (size_t i = 0; i < out.size(); ++i)
    EXPECT_NEAR(
        out[i],
        0.5 * std::lerp(1.0, target, std::min(1.0, double(i / 2 + 1) / 1200)),
        1e-14);
}

TEST(OutputStage, SimultaneousVolumeAndPreampRampsMultiplyAtEachFrame) {
  constexpr size_t frames = kRate / 40;
  const auto signal = asBytes(std::vector<double>(2 * (frames + 1), 1.0));
  for (const size_t chunk : {size_t(37), frames}) {
    Stage s(pcm(PCM_FLOAT64_LE), signal);
    readSamples<double>(*s.stage, 2);
    s.stage->setGain(0.25);
    s.stage->setRoomEq({nullptr, 20 * std::log10(0.5)});
    const auto result = readAll(*s.stage, chunk * 2 * sizeof(double));
    ASSERT_EQ(result.size(), frames * 2 * sizeof(double));
    for (size_t i = 0; i < frames; ++i) {
      double sample;
      std::memcpy(&sample, result.data() + 2 * i * sizeof(double),
                  sizeof(sample));
      const double progress = double(i + 1) / frames;
      ASSERT_NEAR(sample, (1 - 0.75 * progress) * (1 - 0.5 * progress), 1e-13)
          << i;
    }
  }
}

TEST(OutputStage, SubwooferCrossoverTracksRateAndResetsOnSeek) {
  for (unsigned rate : {44100u, 96000u, 384000u}) {
    const StreamAudioFormat mono{rate, 1, 64, PCM_FLOAT64_LE};
    std::vector<double> tone(rate);
    for (size_t i = 0; i < tone.size(); ++i)
      tone[i] = 0.5 * std::sin(2 * std::numbers::pi * 120 * i / rate);
    auto source = std::make_shared<PcmSource>(mono, asBytes(tone));
    OutputStage stage({}, 1, {}, SpeakerMap::parse("R SUB L -"), 120);
    stage.connectTo(source);
    const auto bytesPerFrame = sizeof(double) * 4;
    EXPECT_EQ(stage.waitForData({}, 17 * bytesPerFrame), 17 * bytesPerFrame);
    EXPECT_EQ(stage.waitForDataFor({}, std::chrono::milliseconds(1),
                                   9 * bytesPerFrame),
              9 * bytesPerFrame);
    EXPECT_EQ(stage.read(nullptr, bytesPerFrame - 1), 0u);
    const auto output = readSamples<double>(stage, rate * 4);
    ASSERT_EQ(output.size(), rate * 4);
    EXPECT_EQ(stage.streamReadPosition(), rate);
    double peak = 0, difference = 0;
    for (size_t i = rate / 2; i < rate; ++i) {
      const auto *frame = &output[i * 4];
      ASSERT_EQ(frame[0], frame[2]);
      ASSERT_EQ(frame[3], 0);
      peak = std::max(peak, std::abs(frame[0]));
      difference = std::max(difference, std::abs(frame[0] - frame[1]));
    }
    EXPECT_NEAR(peak, 0.25, 0.0001);
    EXPECT_LT(difference, 1e-8);
    ASSERT_EQ(stage.seekTo(0), 0u);
    EXPECT_EQ(asBytes(output), readAll(stage, bytesPerFrame * 73 + 1));
  }
}

TEST(OutputStage, OppositePolarityBassCancelsInTheSubwoofer) {
  std::vector<double> stereo;
  for (size_t i = 0; i < kRate; ++i) {
    const double sample = std::sin(2 * std::numbers::pi * 40 * i / kRate);
    stereo.insert(stereo.end(), {sample, -sample});
  }
  OutputStage stage({}, 1, {}, SpeakerMap{}, 80);
  stage.connectTo(
      std::make_shared<PcmSource>(pcm(PCM_FLOAT64_LE), asBytes(stereo)));
  const auto output = readSamples<double>(stage, kRate * 3);
  ASSERT_EQ(output.size(), kRate * 3);
  for (size_t i = 0; i < kRate; ++i) {
    ASSERT_EQ(output[i * 3], -output[i * 3 + 1]);
    ASSERT_EQ(output[i * 3 + 2], 0);
  }
}

TEST(OutputStage, SubwooferUsesTheCorrectedStereoPairAndFollowsVolume) {
  auto profile = std::make_shared<peq::Profile>();
  profile->left = {{peq::Type::HighPass, 150, 0, 0.707}};
  OutputStage stage({}, 1, {}, SpeakerMap{}, 80);
  stage.setRoomEq({profile, 0});
  stage.setGain(0.25);
  stage.connectTo(std::make_shared<PcmSource>(
      pcm(PCM_FLOAT64_LE), asBytes(std::vector<double>(2 * kRate, 0.5))));
  const auto output = readSamples<double>(stage, 3 * kRate);
  ASSERT_EQ(output.size(), 3 * kRate);
  EXPECT_NEAR(output.back(), 0.0625, 1e-9);
}

namespace {
/// Four windows of half of full scale on both channels, or on one.
std::vector<uint8_t> halfScale(unsigned channels) {
  return asBytes(std::vector<int16_t>(kRate / 100 * 4 * channels, 16384));
}

/// What @p meter measured, all of it heard.
std::vector<LevelWindow> measured(LevelMeter &meter) {
  const auto now = LevelMeter::Clock::now();
  meter.written(0, kRate, now);
  return meter.heardBy(now);
}
} // namespace

TEST(OutputStage, MetersWhatItPutsOutBeforeTheVolume) {
  Stage s(pcm(PCM16_LE), halfScale(2));
  const auto meter = std::make_shared<LevelMeter>();
  meter->enable(true);
  s.stage->meterTo(meter);
  s.stage->setGain(0.25);
  readAll(*s.stage, 4096);
  const auto windows = measured(*meter);
  ASSERT_EQ(windows.size(), 4u);
  for (const auto &window : windows) {
    EXPECT_FLOAT_EQ(window.peak[0], 0.5f);
    EXPECT_FLOAT_EQ(window.rms[1], 0.5f);
  }
}

TEST(OutputStage, MetersTheUntouchedPassThroughWithoutTouchingIt) {
  const auto bytes = halfScale(2);
  Stage s(pcm(PCM16_LE), bytes);
  const auto meter = std::make_shared<LevelMeter>();
  meter->enable(true);
  s.stage->meterTo(meter);
  EXPECT_EQ(readAll(*s.stage, 4096), bytes);
  const auto windows = measured(*meter);
  ASSERT_EQ(windows.size(), 4u);
  EXPECT_FLOAT_EQ(windows[0].peak[1], 0.5f);
}

TEST(OutputStage, MetersMonoOnBothChannels) {
  Stage s(pcm(PCM16_LE, 1), halfScale(1));
  const auto meter = std::make_shared<LevelMeter>();
  meter->enable(true);
  s.stage->meterTo(meter);
  readAll(*s.stage, 4096);
  const auto windows = measured(*meter);
  ASSERT_EQ(windows.size(), 4u);
  EXPECT_FLOAT_EQ(windows[0].peak[0], 0.5f);
  EXPECT_FLOAT_EQ(windows[0].peak[1], 0.5f);
}

TEST(OutputStage, MetersAFadeOutAsItIsHeard) {
  Stage s(pcm(PCM16_LE), halfScale(2));
  const auto meter = std::make_shared<LevelMeter>();
  meter->enable(true);
  s.stage->meterTo(meter);
  readSamples<int16_t>(*s.stage, 2 * kRate / 100);
  // The fade out takes the next window, falling straight from half of full
  // scale to nothing: its RMS is 0.5 / sqrt(3). What is read after it plays
  // as silence.
  s.stage->fadeOut();
  readAll(*s.stage, 4096);
  const auto windows = measured(*meter);
  ASSERT_EQ(windows.size(), 4u);
  EXPECT_FLOAT_EQ(windows[0].rms[0], 0.5f);
  EXPECT_NEAR(windows[1].rms[0], 0.5 / std::sqrt(3.0), 0.005);
  EXPECT_NEAR(windows[1].rms[1], 0.5 / std::sqrt(3.0), 0.005);
  for (const auto &window : {windows[2], windows[3]}) {
    EXPECT_EQ(window.peak[0], 0.0f);
    EXPECT_EQ(window.rms[1], 0.0f);
  }
}
