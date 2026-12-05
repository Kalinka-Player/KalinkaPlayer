#include "MusepackStreamDecoder.h"

#include "AudioGraphHttpStream.h"
#include "ContainerTestSupport.h"
#include "FileInputNode.h"
#include "LocalHttpServer.h"
#include "StallingFileInput.h"
#include "TestHelpers.h"

#include <atomic>
#include <cmath>
#include <cstring>
#include <fstream>
#include <future>
#include <iterator>

namespace {
using namespace std::chrono_literals;
using container_test::Bytes;
using container_test::BytesInput;
using container_test::drain;

constexpr size_t kRate = 44100;
constexpr size_t kFrames = kRate * 6;
constexpr size_t kFrameBytes = 2 * sizeof(float);
// What libmpcdec decodes of click.mpc, the SV7 fixture.
constexpr size_t kClickFrames = 2717;

std::string fixture(const char *name = "ladder.mpc") {
  return std::string(KALINKA_TEST_DATA_DIR) + "/" + name;
}

Bytes encoded(const char *name = "ladder.mpc") {
  std::ifstream file(fixture(name), std::ios::binary);
  return {std::istreambuf_iterator<char>(file),
          std::istreambuf_iterator<char>()};
}

// The ladder's level during `second` at full scale 1.0 (tests/data/README.md).
float levelOf(size_t second) {
  return float((0.10 + 0.15 * double(second)) * 32000 / 32768);
}

// The peak of stereo float `pcm` during its `second`, away from the steps.
float levelAt(const Bytes &pcm, size_t second) {
  const auto from = (second * kRate + kRate / 10) * kFrameBytes;
  const auto to = ((second + 1) * kRate - kRate / 10) * kFrameBytes;
  float loudest = 0;
  for (auto at = from; at < to && at + sizeof(float) <= pcm.size();
       at += sizeof(float)) {
    float sample;
    std::memcpy(&sample, pcm.data() + at, sizeof sample);
    loudest = std::max(loudest, std::abs(sample));
  }
  return loudest;
}

TEST(MusepackStreamDecoderTest, DecodesSv8ToFloatAtTheEncodedLevels) {
  auto source = std::make_shared<FileInputNode>(7, fixture());
  MusepackStreamDecoder decoder(7, 4096);
  decoder.connectTo(source);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->format.sampleRate, kRate);
  EXPECT_EQ(state.streamInfo->format.channels, 2u);
  EXPECT_EQ(state.streamInfo->format.bitsPerSample, 32u);
  EXPECT_EQ(state.streamInfo->format.sampleFormat,
            AudioSampleFormat::PCM_FLOAT32_LE);
  EXPECT_EQ(state.streamInfo->streamSize, kFrames);
  EXPECT_EQ(state.streamId, 7);

  const auto pcm = drain(decoder);
  ASSERT_EQ(pcm.size(), kFrames * kFrameBytes);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
  for (size_t second = 0; second < 6; ++second)
    EXPECT_NEAR(levelAt(pcm, second), levelOf(second), 0.01) << second;
}

TEST(MusepackStreamDecoderTest, DecodesSv7) {
  auto source = std::make_shared<FileInputNode>(1, fixture("click.mpc"));
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->format.sampleRate, kRate);
  EXPECT_EQ(state.streamInfo->format.channels, 2u);
  EXPECT_EQ(state.streamInfo->format.sampleFormat,
            AudioSampleFormat::PCM_FLOAT32_LE);
  EXPECT_EQ(state.streamInfo->streamSize, kClickFrames);
  EXPECT_EQ(drain(decoder).size(), kClickFrames * kFrameBytes);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
}

TEST(MusepackStreamDecoderTest, PlaysSv7FromASourceThatCannotSeek) {
  auto file = std::make_shared<FileInputNode>(1, fixture("click.mpc"));
  MusepackStreamDecoder reference(1, 4096);
  reference.connectTo(file);
  auto source = std::make_shared<BytesInput>(encoded("click.mpc"), false);
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  const auto pcm = drain(decoder);
  EXPECT_EQ(pcm, drain(reference));
  EXPECT_EQ(pcm.size(), kClickFrames * kFrameBytes);
  EXPECT_EQ(decoder.seekTo(0), static_cast<size_t>(-1));
}

TEST(MusepackStreamDecoderTest, PlaysSv7OverHttpWithoutRanges) {
  LocalHttpServer server(fixture("click.mpc"));
  auto source =
      std::make_shared<AudioGraphHttpStream>(1, server.url("/whole"), 16384);
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  EXPECT_EQ(drain(decoder).size(), kClickFrames * kFrameBytes);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
}

TEST(MusepackStreamDecoderTest, StartsAtItsOffset) {
  auto source = std::make_shared<FileInputNode>(1, fixture());
  MusepackStreamDecoder decoder(1, 4096, 2000);
  decoder.connectTo(source);
  ASSERT_EQ(waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s).state,
            AudioGraphNodeState::STREAMING);
  EXPECT_EQ(decoder.streamReadPosition(), 2 * kRate);

  const auto pcm = drain(decoder);
  EXPECT_EQ(pcm.size(), (kFrames - 2 * kRate) * kFrameBytes);
  EXPECT_NEAR(levelAt(pcm, 0), levelOf(2), 0.01);
}

TEST(MusepackStreamDecoderTest, SeeksWhileBufferIsFullAndAfterEndOfStream) {
  auto source = std::make_shared<FileInputNode>(1, fixture());
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  ASSERT_EQ(decoder.waitForDataFor({}, 5s, 4096), 4096);
  ASSERT_EQ(decoder.seekTo(kRate * 4), kRate * 4);
  auto pcm = drain(decoder);
  ASSERT_EQ(pcm.size(), kRate * 2 * kFrameBytes);
  EXPECT_NEAR(levelAt(pcm, 0), levelOf(4), 0.01);
  ASSERT_EQ(decoder.seekTo(kFrames + 1), kFrames);
  EXPECT_TRUE(drain(decoder).empty());
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
  ASSERT_EQ(decoder.seekTo(0), 0);
  EXPECT_EQ(drain(decoder).size(), kFrames * kFrameBytes);
}

struct SeekCase {
  const char *name;
  size_t frames;
  size_t first;
  size_t target;
};

// SV7 reads frame by frame to its target. The ladder's seek table holds every
// other packet, so SV8 reads past one packet to reach either target.
const SeekCase kSeekCases[] = {
    {"click.mpc", kClickFrames, 300, 1500},
    {"ladder.mpc", kFrames, kRate * 2, kRate * 3 + 1234}};

TEST(MusepackStreamDecoderTest, ASeekPlaysWhatDecodingStraightThroughDoes) {
  for (const auto &c : kSeekCases) {
    SCOPED_TRACE(c.name);
    auto source = std::make_shared<FileInputNode>(1, fixture(c.name));
    MusepackStreamDecoder decoder(1, 4096);
    decoder.connectTo(source);
    const auto reference = drain(decoder);
    ASSERT_EQ(reference.size(), c.frames * kFrameBytes);

    ASSERT_EQ(decoder.seekTo(c.target), c.target);
    EXPECT_EQ(drain(decoder), Bytes(reference.begin() + c.target * kFrameBytes,
                                    reference.end()));
  }
}

TEST(MusepackStreamDecoderTest,
     LaterSeekInterruptsStalledSeekAndResumesAtItsTarget) {
  for (const auto &c : kSeekCases) {
    SCOPED_TRACE(c.name);
    auto source = std::make_shared<StallingFileInput>(fixture(c.name));
    MusepackStreamDecoder decoder(1, 4096);
    decoder.connectTo(source);
    const auto reference = drain(decoder);
    ASSERT_EQ(reference.size(), c.frames * kFrameBytes);

    source->stall();
    auto first =
        std::async(std::launch::async, [&] { return decoder.seekTo(c.first); });
    EXPECT_TRUE(source->waitUntilStalled());
    const auto firstStatus = first.wait_for(1s);
    if (firstStatus != std::future_status::ready) {
      source->release();
    }
    EXPECT_EQ(first.get(), c.first);
    ASSERT_EQ(firstStatus, std::future_status::ready);

    auto second = std::async(std::launch::async,
                             [&] { return decoder.seekTo(c.target); });
    EXPECT_TRUE(source->waitUntilStalled(2));
    EXPECT_EQ(second.wait_for(1s), std::future_status::ready);
    EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::PREPARING);
    source->release();
    EXPECT_EQ(second.get(), c.target);

    const auto resumed = drain(decoder);
    ASSERT_NE(decoder.getState().state, AudioGraphNodeState::ERROR)
        << decoder.getState().toString();
    EXPECT_EQ(resumed, Bytes(reference.begin() + c.target * kFrameBytes,
                             reference.end()));
    EXPECT_EQ(decoder.streamReadPosition(), c.frames);
  }
}

TEST(MusepackStreamDecoderTest, ReportsSeekFailureAfterAcknowledgement) {
  auto source = std::make_shared<StallingFileInput>(fixture());
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  ASSERT_EQ(drain(decoder).size(), kFrames * kFrameBytes);

  source->stall();
  auto seeking =
      std::async(std::launch::async, [&] { return decoder.seekTo(kRate * 2); });
  EXPECT_TRUE(source->waitUntilStalled());
  EXPECT_EQ(seeking.wait_for(1s), std::future_status::ready);
  source->release(true);
  EXPECT_EQ(seeking.get(), kRate * 2);

  const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->source, StreamErrorSource::DECODER);
  EXPECT_EQ(state.error->message, "Test input failed during seek");
  EXPECT_EQ(decoder.waitForDataFor({}, 1s, 1), 0);
  EXPECT_EQ(decoder.seekTo(0), static_cast<size_t>(-1));
}

/// @brief A BytesInput that refuses every move once told to.
class RefusingInput : public BytesInput {
public:
  using BytesInput::BytesInput;
  std::atomic<bool> refuses = false;
  size_t seekTo(size_t n) override {
    return refuses ? size_t(-1) : BytesInput::seekTo(n);
  }
};

TEST(MusepackStreamDecoderTest, FailsASeekItsSourceRefuses) {
  auto source = std::make_shared<RefusingInput>(encoded());
  MusepackStreamDecoder decoder(1, 4096, 4000);
  decoder.connectTo(source);
  // Full, so the seek finds the worker writing rather than reading.
  ASSERT_EQ(decoder.waitForDataFor({}, 5s, 4096), 4096);

  source->refuses = true;
  ASSERT_EQ(decoder.seekTo(kRate), kRate);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->message, "Musepack seek failed");
}

/// @brief A BytesInput that answers every move with where it stands, as an
/// HTTP stream without ranges does once its bytes have all been read.
class ReadsOnInput : public BytesInput {
public:
  using BytesInput::BytesInput;
  size_t seekTo(size_t) override { return position; }
};

TEST(MusepackStreamDecoderTest, ASourceThatOnlyReadsOnCannotSeek) {
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(std::make_shared<ReadsOnInput>(encoded("click.mpc")));
  EXPECT_EQ(drain(decoder).size(), kClickFrames * kFrameBytes);
  EXPECT_EQ(decoder.seekTo(0), static_cast<size_t>(-1));
}

TEST(MusepackStreamDecoderTest, DecodesMono) {
  auto source = std::make_shared<FileInputNode>(1, fixture("mono.mpc"));
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->format.channels, 1u);
  EXPECT_EQ(drain(decoder).size(), kRate / 2 * sizeof(float));
}

TEST(MusepackStreamDecoderTest, ReadsASourceThatHandsOutAFewBytesAtATime) {
  auto file = std::make_shared<FileInputNode>(1, fixture());
  MusepackStreamDecoder reference(1, 4096);
  reference.connectTo(file);
  auto source = std::make_shared<BytesInput>(encoded());
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  EXPECT_EQ(drain(decoder), drain(reference));
}

TEST(MusepackStreamDecoderTest, PlaysAfterAnId3v2Tag) {
  Bytes tagged = {'I', 'D', '3', 4, 0, 0, 0, 0, 0, 100};
  tagged.resize(tagged.size() + 100);
  const auto audio = encoded();
  tagged.insert(tagged.end(), audio.begin(), audio.end());
  auto source = std::make_shared<BytesInput>(std::move(tagged));
  MusepackStreamDecoder decoder(1, 4096, 2000);
  decoder.connectTo(source);
  const auto pcm = drain(decoder);
  EXPECT_EQ(pcm.size(), (kFrames - 2 * kRate) * kFrameBytes);
  EXPECT_NEAR(levelAt(pcm, 0), levelOf(2), 0.01);
}

TEST(MusepackStreamDecoderTest, ReadsPastALongId3v2TagWhereItCannotMove) {
  constexpr size_t kTagBytes = 300000;
  Bytes tagged = {'I', 'D', '3', 4, 0, 0};
  // ID3v2 gives its size in four 7-bit bytes.
  for (const int shift : {21, 14, 7, 0})
    tagged.push_back(uint8_t(kTagBytes >> shift & 0x7f));
  tagged.resize(tagged.size() + kTagBytes);
  const auto audio = encoded("click.mpc");
  tagged.insert(tagged.end(), audio.begin(), audio.end());
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(std::make_shared<BytesInput>(std::move(tagged), false));
  EXPECT_EQ(drain(decoder).size(), kClickFrames * kFrameBytes);
}

TEST(MusepackStreamDecoderTest, AnSv8FileNeedsASourceThatSeeks) {
  auto source = std::make_shared<BytesInput>(encoded(), false);
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->source, StreamErrorSource::DECODER);
  EXPECT_EQ(state.error->message, "Musepack open failed");
}

TEST(MusepackStreamDecoderTest,
     RejectsInvalidInputAndUnblocksReadersAndSeekers) {
  for (auto bytes : {Bytes{}, Bytes(100, 'x'), encoded("ladder.flac"),
                     encoded("ladder.ogg")}) {
    auto source = std::make_shared<BytesInput>(std::move(bytes));
    MusepackStreamDecoder decoder(1, 4096);
    decoder.connectTo(source);
    const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
    ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
    ASSERT_TRUE(state.error);
    EXPECT_EQ(state.error->source, StreamErrorSource::DECODER);
    EXPECT_EQ(decoder.waitForDataFor({}, 1s, 1), 0);
    EXPECT_EQ(decoder.seekTo(0), static_cast<size_t>(-1));
  }
}

/// @brief A BytesInput that keeps every move asked of it, as from and to.
class MoveRecordingInput : public BytesInput {
public:
  using BytesInput::BytesInput;
  std::vector<std::pair<size_t, size_t>> moves;
  size_t seekTo(size_t n) override {
    moves.emplace_back(position, n);
    return BytesInput::seekTo(n);
  }
};

TEST(MusepackStreamDecoderTest, ReadsThroughAShortWayForwardInsteadOfMoving) {
  auto source = std::make_shared<MoveRecordingInput>(encoded());
  MusepackStreamDecoder decoder(1, 4096, 2000);
  decoder.connectTo(source);
  ASSERT_EQ(waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s).state,
            AudioGraphNodeState::STREAMING);
  ASSERT_EQ(decoder.seekTo(kRate * 4), kRate * 4);
  EXPECT_EQ(drain(decoder).size(), kRate * 2 * kFrameBytes);
  for (const auto &[from, to] : source->moves)
    EXPECT_LE(to, from) << "moved forward from " << from;
}

TEST(MusepackStreamDecoderTest, PlaysAndSeeksOverRangedHttp) {
  LocalHttpServer server(fixture());
  auto source =
      std::make_shared<AudioGraphHttpStream>(1, server.url("/ranged"), 16384);
  MusepackStreamDecoder decoder(1, 4096, 2000);
  decoder.connectTo(source);
  ASSERT_EQ(waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s).state,
            AudioGraphNodeState::STREAMING);
  EXPECT_EQ(decoder.streamReadPosition(), 2 * kRate);
  ASSERT_EQ(decoder.seekTo(kRate * 4 + 777), kRate * 4 + 777);
  const auto pcm = drain(decoder);
  EXPECT_EQ(pcm.size(), (kRate * 2 - 777) * kFrameBytes);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_NEAR(levelAt(pcm, 1), levelOf(5), 0.01);
}

TEST(MusepackStreamDecoderTest, AFileCutShortFails) {
  // SV8 loses the seek table its header points to; SV7 plays up to the cut.
  const std::tuple<const char *, const char *, bool> cases[] = {
      {"ladder.mpc", "Musepack open failed", false},
      {"click.mpc", "Musepack decode failed", true}};
  for (const auto &[name, message, played] : cases) {
    SCOPED_TRACE(name);
    auto bytes = encoded(name);
    bytes.resize(bytes.size() * 2 / 3);
    MusepackStreamDecoder decoder(1, 4096);
    decoder.connectTo(std::make_shared<BytesInput>(std::move(bytes)));
    const auto pcm = drain(decoder);
    const auto state = decoder.getState();
    EXPECT_EQ(state.state, AudioGraphNodeState::ERROR);
    ASSERT_TRUE(state.error);
    EXPECT_EQ(state.error->source, StreamErrorSource::DECODER);
    EXPECT_EQ(state.error->message, message);
    EXPECT_EQ(!pcm.empty(), played);
  }
}

/// @brief A BytesInput that claims more bytes than libmpcdec can address.
class OversizedInput : public BytesInput {
public:
  using BytesInput::BytesInput;
  StreamState getState() override {
    auto state = BytesInput::getState();
    state.streamInfo->streamSize = size_t(1) << 31;
    return state;
  }
};

TEST(MusepackStreamDecoderTest, RefusesAFileLargerThanItsOffsetsReach) {
  for (const char *name : {"ladder.mpc", "click.mpc"}) {
    SCOPED_TRACE(name);
    MusepackStreamDecoder decoder(1, 4096);
    decoder.connectTo(std::make_shared<OversizedInput>(encoded(name)));
    const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
    EXPECT_EQ(state.state, AudioGraphNodeState::ERROR);
    ASSERT_TRUE(state.error);
    EXPECT_EQ(state.error->message, "Musepack file is larger than 2 GiB");
  }
}

TEST(MusepackStreamDecoderTest, PreservesHttpErrors) {
  LocalHttpServer server(fixture());
  auto source =
      std::make_shared<AudioGraphHttpStream>(1, server.url("/missing"), 16384);
  MusepackStreamDecoder decoder(1, 4096);
  decoder.connectTo(source);
  const auto state = waitForStatus(decoder, AudioGraphNodeState::ERROR, 5s);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->source, StreamErrorSource::HTTP_STREAM);
  EXPECT_EQ(decoder.waitForDataFor({}, 1s, 1), 0);
}

TEST(MusepackStreamDecoderTest,
     DisconnectUnblocksAFullBufferAndAllowsReconnect) {
  auto source = std::make_shared<FileInputNode>(1, fixture());
  auto decoder = std::make_shared<MusepackStreamDecoder>(1, 4096);
  decoder->connectTo(source);
  ASSERT_EQ(decoder->waitForDataFor({}, 5s, 4096), 4096);
  ASSERT_TRUE(
      returnsWithin([decoder, source] { decoder->disconnect(source); }, 1s));
  EXPECT_EQ(decoder->seekTo(0), static_cast<size_t>(-1));
  source = std::make_shared<FileInputNode>(1, fixture());
  decoder->connectTo(source);
  EXPECT_EQ(drain(*decoder).size(), kFrames * kFrameBytes);
}
} // namespace
