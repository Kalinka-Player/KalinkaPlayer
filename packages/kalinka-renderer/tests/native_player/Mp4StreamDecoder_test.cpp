#include "AacTestData.h"
#include "AudioGraphHttpStream.h"
#include "ContainerTestSupport.h"
#include "DashTestData.h"
#include "FileInputNode.h"
#include "LocalHttpServer.h"
#include "Mp4StreamDecoder.h"

#include <gtest/gtest.h>

#include <thread>

namespace {
using container_test::Bytes;
using container_test::BytesInput;
using container_test::drain;
using namespace std::chrono_literals;

constexpr size_t BUFFER_SIZE = 16384;
const char *const LAYOUTS[] = {
    "tones.m4a", "tones-index-last.m4a", "tones-fragmented.m4a",
    "tones-fragmented-sidx.m4a", "tones-fragmented-mixed.m4a"};

Bytes decodeFile(const std::string &name, size_t startOffsetMs = 0) {
  Mp4StreamDecoder decoder(1, BUFFER_SIZE, startOffsetMs);
  decoder.connectTo(std::make_shared<FileInputNode>(1, aacFixturePath(name)));
  return drain(decoder);
}

void waitStreaming(AudioGraphOutputNode &node) {
  const auto deadline = std::chrono::steady_clock::now() + 3s;
  while (node.getState().state == AudioGraphNodeState::PREPARING &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(1ms);
  ASSERT_EQ(node.getState().state, AudioGraphNodeState::STREAMING);
}

/// tones.m4a with its edit to start at media time `start` and last
/// `lengthMs` movie milliseconds.
Bytes withEdit(uint32_t start, uint32_t lengthMs) {
  auto file = aacFixture("tones.m4a");
  const std::string_view type = "elst";
  const auto elst =
      std::search(file.begin(), file.end(), type.begin(), type.end());
  const auto put = [&](size_t at, uint32_t value) {
    for (int i = 0; i < 4; ++i)
      elst[at + i] = uint8_t(value >> (24 - 8 * i));
  };
  put(12, lengthMs);
  put(16, start);
  return file;
}

const Bytes &reference() {
  static const auto pcm = decodeFile("tones.m4a");
  return pcm;
}

/// The verbatim and 24-bit ALAC fixtures stop after 0.1 s.
constexpr size_t SHORT_ALAC_FRAMES = 4410, SHORT_ALAC_24_FRAMES = 9600;

Bytes firstFrames(Bytes pcm, size_t frames, size_t frameBytes) {
  pcm.resize(frames * frameBytes);
  return pcm;
}

/// The left channel of 16-bit stereo `pcm`.
Bytes leftChannel(const Bytes &pcm) {
  Bytes left;
  for (size_t i = 0; i + 4 <= pcm.size(); i += 4)
    left.insert(left.end(), pcm.begin() + i, pcm.begin() + i + 2);
  return left;
}
} // namespace

TEST(Mp4StreamDecoder, EveryLayoutPlaysTheSameAudio) {
  ASSERT_EQ(reference().size(), TONES_FRAMES * 4);
  EXPECT_GT(tonesSnr(reference()), 25);
  for (const auto *name : LAYOUTS) {
    SCOPED_TRACE(name);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(std::make_shared<FileInputNode>(1, aacFixturePath(name)));
    waitStreaming(decoder);
    const auto info = decoder.getState().streamInfo;
    ASSERT_TRUE(info);
    EXPECT_EQ(info->format.sampleRate, 44100u);
    EXPECT_EQ(info->format.channels, 2u);
    EXPECT_EQ(info->format.sampleFormat, PCM16_LE);
    EXPECT_EQ(drain(decoder), reference());
    EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
    EXPECT_EQ(decoder.streamReadPosition(), long(TONES_FRAMES));
  }
}

TEST(Mp4StreamDecoder, KnowsTheLengthOfEveryLayout) {
  for (const auto *name : LAYOUTS) {
    SCOPED_TRACE(name);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(std::make_shared<FileInputNode>(1, aacFixturePath(name)));
    waitStreaming(decoder);
    EXPECT_EQ(decoder.getState().streamInfo->streamSize, TONES_FRAMES);
  }
}

TEST(Mp4StreamDecoder, PlaysFragmentsWithoutAnIndexButCannotSeek) {
  auto file = aacFixture("tones-fragmented.m4a");
  const auto mfra = mp4::boxes(file).back();
  ASSERT_EQ(mfra.type, "mfra");
  file.resize(mfra.offset);
  Mp4StreamDecoder decoder(1, BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(file));
  waitStreaming(decoder);
  EXPECT_EQ(decoder.getState().streamInfo->streamSize, 0u);
  EXPECT_EQ(decoder.seekTo(1000), size_t(-1));
  EXPECT_EQ(drain(decoder), reference());
}

TEST(Mp4StreamDecoder, SaysWhereALengthIsOnlyTheHeadersRoundedDuration) {
  auto file = aacFixture("tones-fragmented.m4a");
  file.resize(mp4::boxes(file).back().offset); // The `mfra` index.
  const auto grown = [&](const char *type) {
    const auto at = std::search(file.begin(), file.end(), type, type + 4) - 1;
    *at += 16;
    return at + 5;
  };
  grown("moov");
  const auto mvex = grown("mvex");
  const Bytes mehd{0, 0, 0, 16, 'm', 'e', 'h', 'd', 0, 0, 0, 0, 0, 0, 5, 0};
  file.insert(mvex, mehd.begin(), mehd.end());
  Mp4StreamDecoder rounded(1, BUFFER_SIZE);
  rounded.connectTo(std::make_shared<BytesInput>(file));
  waitStreaming(rounded);
  EXPECT_GT(rounded.getState().streamInfo->streamSize, 0u);
  EXPECT_TRUE(rounded.getState().streamInfo->sizeEstimated);

  Mp4StreamDecoder listed(1, BUFFER_SIZE);
  listed.connectTo(
      std::make_shared<BytesInput>(aacFixture("tones-fragmented.m4a")));
  waitStreaming(listed);
  EXPECT_FALSE(listed.getState().streamInfo->sizeEstimated);
}

TEST(Mp4StreamDecoder, FallsBackToTheTrailingIndexPastABrokenSidx) {
  auto file = aacFixture("tones-fragmented-sidx.m4a");
  const auto top = mp4::boxes(file);
  const auto sidx = *std::ranges::find_if(
      top, [](const auto &item) { return item.type == "sidx"; });
  const size_t width = sidx.payload[0] ? 8 : 4;
  // The reference count, now one more than the box holds.
  file[sidx.offset + sidx.header + 12 + 2 * width + 3] += 1;
  Mp4StreamDecoder decoder(1, BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(file));
  waitStreaming(decoder);
  EXPECT_EQ(decoder.getState().streamInfo->streamSize, TONES_FRAMES);
  ASSERT_EQ(decoder.seekTo(30000), 30000u);
  EXPECT_EQ(drain(decoder).size(), (TONES_FRAMES - 30000) * 4);
}

TEST(Mp4StreamDecoder, ReadsThroughShortGapsRatherThanSeekingOverThem) {
  struct CountingInput : BytesInput {
    using BytesInput::BytesInput;
    size_t seeks = 0;
    size_t seekTo(size_t n) override {
      ++seeks;
      return BytesInput::seekTo(n);
    }
  };
  auto input =
      std::make_shared<CountingInput>(aacFixture("tones-index-last.m4a"));
  Mp4StreamDecoder decoder(1, BUFFER_SIZE);
  decoder.connectTo(input);
  EXPECT_EQ(drain(decoder), reference());
  // The probe, then back from the index to the audio it follows.
  EXPECT_EQ(input->seeks, 2u);
}

TEST(Mp4StreamDecoder, PlaysWhatTheEditListSelects) {
  // Apple's encoders prime with 2112 frames, 1088 more than the decoder
  // drops; the length then overruns the timeline, which bounds it.
  Mp4StreamDecoder apple(1, BUFFER_SIZE);
  apple.connectTo(std::make_shared<BytesInput>(withEdit(2112, 1250)));
  waitStreaming(apple);
  EXPECT_EQ(apple.getState().streamInfo->streamSize, TONES_FRAMES - 1088);
  EXPECT_EQ(drain(apple),
            Bytes(reference().begin() + 1088 * 4, reference().end()));

  Mp4StreamDecoder shorter(1, BUFFER_SIZE);
  shorter.connectTo(std::make_shared<BytesInput>(withEdit(1024, 1000)));
  waitStreaming(shorter);
  EXPECT_EQ(shorter.getState().streamInfo->streamSize, 44100u);
  ASSERT_EQ(shorter.seekTo(30000), 30000u);
  EXPECT_LE(
      maxDifference(drain(shorter), Bytes(reference().begin() + 30000 * 4,
                                          reference().begin() + 44100 * 4)),
      64);
}

TEST(Mp4StreamDecoder, PlaysFlacInMp4BitExact) {
  EXPECT_EQ(decodeFile("ramp-flac.mp4"), rampPcm(16));
  EXPECT_EQ(decodeFile("ramp-flac.mp4", 500), rampPcm(16, 22050));
}

TEST(Mp4StreamDecoder, PlaysAlacInMp4BitExact) {
  EXPECT_EQ(decodeFile("ramp-alac.m4a"), rampPcm(16));
  EXPECT_EQ(decodeFile("ramp-alac.m4a", 500), rampPcm(16, 22050));
  EXPECT_EQ(decodeFile("ramp-alac-mono.m4a"), leftChannel(rampPcm(16)));
  EXPECT_EQ(decodeFile("ramp-alac-verbatim.m4a"),
            firstFrames(rampPcm(16), SHORT_ALAC_FRAMES, 4));
  EXPECT_EQ(decodeFile("ramp-alac-24.m4a"),
            firstFrames(rampPcm(24), SHORT_ALAC_24_FRAMES, 8));
  EXPECT_EQ(decodeFile("ramp-alac-24.m4a", 50),
            firstFrames(rampPcm(24, 4800), SHORT_ALAC_24_FRAMES - 4800, 8));
}

TEST(Mp4StreamDecoder, KeepsTheDepthOfAlac) {
  const std::pair<const char *, StreamAudioFormat> cases[] = {
      {"ramp-alac.m4a", {44100, 2, 16, PCM16_LE}},
      {"ramp-alac-mono.m4a", {44100, 1, 16, PCM16_LE}},
      {"ramp-alac-24.m4a", {96000, 2, 24, PCM24_LE}},
  };
  for (const auto &[name, format] : cases) {
    SCOPED_TRACE(name);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(std::make_shared<FileInputNode>(1, aacFixturePath(name)));
    waitStreaming(decoder);
    EXPECT_EQ(decoder.getState().streamInfo->format, format);
  }
}

TEST(Mp4StreamDecoder, SeeksInEveryLayout) {
  for (const auto *name : LAYOUTS) {
    for (size_t target : {size_t(0), size_t(1000), size_t(30000), size_t(43008),
                          TONES_FRAMES}) {
      SCOPED_TRACE(std::string(name) + " " + std::to_string(target));
      Mp4StreamDecoder decoder(1, BUFFER_SIZE);
      decoder.connectTo(
          std::make_shared<FileInputNode>(1, aacFixturePath(name)));
      waitStreaming(decoder);
      ASSERT_EQ(decoder.seekTo(target), target);
      const auto pcm = drain(decoder);
      ASSERT_EQ(pcm.size(), (TONES_FRAMES - target) * 4);
      if (!pcm.empty())
        EXPECT_GT(tonesSnr(pcm, target), 22);
      EXPECT_EQ(decoder.streamReadPosition(), long(TONES_FRAMES));
    }
  }
}

TEST(Mp4StreamDecoder, StartsAtAnOffset) {
  for (const auto *name : LAYOUTS) {
    SCOPED_TRACE(name);
    const auto pcm = decodeFile(name, 500);
    ASSERT_EQ(pcm.size(), (TONES_FRAMES - 22050) * 4);
    EXPECT_GT(tonesSnr(pcm, 22050), 22);
  }
}

TEST(Mp4StreamDecoder, PlaysWhatASequentialSourceAllows) {
  for (const auto *name :
       {"tones.m4a", "tones-fragmented.m4a", "tones-fragmented-mixed.m4a"}) {
    SCOPED_TRACE(name);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(
        std::make_shared<BytesInput>(aacFixture(name), false, false));
    waitStreaming(decoder);
    EXPECT_EQ(decoder.seekTo(1000), size_t(-1));
    EXPECT_EQ(drain(decoder), reference());
  }
  Mp4StreamDecoder late(1, BUFFER_SIZE);
  late.connectTo(
      std::make_shared<BytesInput>(aacFixture("tones-index-last.m4a"), false));
  EXPECT_TRUE(drain(late).empty());
  ASSERT_TRUE(late.getState().error);
  EXPECT_EQ(late.getState().error->message,
            "This MP4 file has its index after the audio and needs a "
            "seekable source");
}

TEST(Mp4StreamDecoder, SeeksOverHttpOnlyWhereTheServerHonoursRanges) {
  LocalHttpServer server(aacFixturePath("tones.m4a"));
  for (const auto &[path, seekable] :
       {std::pair{"/ranged", true}, std::pair{"/whole", false}}) {
    SCOPED_TRACE(path);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(
        std::make_shared<AudioGraphHttpStream>(1, server.url(path), 65536));
    waitStreaming(decoder);
    EXPECT_EQ(decoder.seekTo(30000), seekable ? 30000 : size_t(-1));
    EXPECT_EQ(drain(decoder).size(),
              (TONES_FRAMES - (seekable ? 30000 : 0)) * 4);
  }
}

TEST(Mp4StreamDecoder, RefusesWhatItCannotPlay) {
  const auto whole = aacFixture("tones.m4a");
  const Bytes half(whole.begin(), whole.begin() + whole.size() / 2);
  const std::tuple<Bytes, bool, const char *> cases[] = {
      // Of known length, the audio box overruns the file; of unknown length,
      // the audio runs out.
      {half, true, "Unsupported or invalid MP4 audio"},
      {half, false, "Truncated MP4 file"},
      {Bytes(64, 0x41), true, "Unsupported or invalid MP4 audio"},
      {Bytes(), true, "The MP4 file has no movie index"},
  };
  for (const auto &[bytes, knownLength, message] : cases) {
    SCOPED_TRACE(message);
    Mp4StreamDecoder decoder(1, BUFFER_SIZE);
    decoder.connectTo(std::make_shared<BytesInput>(bytes, true, knownLength));
    drain(decoder);
    const auto state = decoder.getState();
    ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
    EXPECT_EQ(state.error->message, message);
  }
}
