#include "AudioGraphHttpStream.h"
#include "AudioStreamSwitcher.h"
#include "FileInputNode.h"
#include "FlacStreamDecoder.h"

#include <FLAC++/encoder.h>

#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <gtest/gtest.h>
#include <iterator>
#include <memory>
#include <unistd.h>

#include "ContainerTestSupport.h"
#include "ErrorFakeNode.h"
#include "LiveInputNode.h"
#include "LocalHttpServer.h"
#include "StallingFileInput.h"
#include "TestHelpers.h"

class FlacStreamDecoderTest : public ::testing::Test {
protected:
  static constexpr size_t bufferSize = 16384;

  void SetUp() override {}
};

TEST_F(FlacStreamDecoderTest, constructor_destructor) {}

TEST_F(FlacStreamDecoderTest, QueuedCueTracksMatchContinuousHttpFlac) {
  using namespace std::chrono_literals;
  const auto path = testFile("tone440.flac");
  FlacStreamDecoder reference(0, bufferSize);
  reference.connectTo(std::make_shared<FileInputNode>(0, path));
  const auto all = container_test::drain(reference);
  ASSERT_EQ(all.size(), 44100 * 4);

  LocalHttpServer server(path);
  auto track = [&](StreamId id, FrameRange range) {
    // Less than one FLAC block. Preparing a seek must not need a reader.
    auto decoder = std::make_shared<FlacStreamDecoder>(id, 256);
    decoder->connectTo(std::make_shared<AudioGraphHttpStream>(
                           id, server.url("/ranged"), 32768, 16384),
                       range);
    return decoder;
  };
  constexpr size_t join = 17 * 588; // A CD sector inside a FLAC block.
  auto first = track(1, {0, join, 44100});
  auto second = track(2, {join, 44100, 44100});
  AudioStreamSwitcher queue;
  queue.connectTo(first);
  queue.connectTo(second);
  for (auto &decoder : {first, second}) {
    ASSERT_GE(decoder->waitForDataFor({}, 3s, 4), 4u);
    const auto state = decoder->getState();
    ASSERT_EQ(state.state, AudioGraphNodeState::STREAMING);
    ASSERT_TRUE(state.streamInfo);
    EXPECT_EQ(state.streamInfo->streamSize,
              decoder == first ? join : 44100 - join);
    EXPECT_EQ(decoder->streamReadPosition(), 0);
  }

  std::vector<uint8_t> heard;
  std::array<uint8_t, 1024> data;
  const auto deadline = std::chrono::steady_clock::now() + 3s;
  while (std::chrono::steady_clock::now() < deadline) {
    const auto state = queue.getState().state;
    if (state == AudioGraphNodeState::FINISHED)
      break;
    if (state == AudioGraphNodeState::SOURCE_CHANGED)
      queue.acceptSourceChange();
    if (queue.waitForDataFor({}, 50ms, 4)) {
      const auto bytes = queue.read(data.data(), data.size());
      heard.insert(heard.end(), data.begin(), data.begin() + bytes);
    }
  }
  EXPECT_EQ(queue.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(first->streamReadPosition(), join);
  EXPECT_EQ(second->streamReadPosition(), 44100 - join);
  EXPECT_EQ(heard, all);
  queue.disconnect(first);
  queue.disconnect(second);
}

TEST_F(FlacStreamDecoderTest, CueResumeAndSeekAreTrackRelative) {
  const auto path = testFile("tone440.flac");
  FlacStreamDecoder reference(0, bufferSize);
  reference.connectTo(std::make_shared<FileInputNode>(0, path));
  const auto all = container_test::drain(reference);
  ASSERT_EQ(all.size(), 44100 * 4);
  constexpr FrameRange range{10001, 25003, 44100};
  FlacStreamDecoder track(1, 512, 100);
  track.connectTo(std::make_shared<FileInputNode>(1, path), range);
  auto check = [&](size_t relative) {
    EXPECT_EQ(container_test::drain(track),
              std::vector<uint8_t>(all.begin() + (range.start + relative) * 4,
                                   all.begin() + range.end * 4));
    EXPECT_EQ(track.streamReadPosition(), range.end - range.start);
  };
  check(4410);
  for (const size_t frame : {15001u, 42000u, 0u, 9876u}) {
    const auto clamped = std::min<size_t>(frame, range.end - range.start);
    ASSERT_EQ(track.seekTo(frame), clamped);
    check(clamped);
  }
}

TEST_F(FlacStreamDecoderTest, CueNearSilenceReusesOverlappingSeekProbes) {
  /// @brief Each reposition would cost a remote range request.
  struct CountedFile : FileInputNode {
    using FileInputNode::FileInputNode;
    size_t seeks = 0;
    size_t seekTo(size_t offset) override {
      ++seeks;
      return FileInputNode::seekTo(offset);
    }
  };
  const auto path = std::filesystem::temp_directory_path() /
                    ("kalinka-cue-" + std::to_string(getpid()) + ".flac");
  constexpr size_t block = 4096;
  constexpr size_t start = 60 * block - 3;
  constexpr size_t frames = 100 * block;
  std::vector<int32_t> samples(frames);
  uint32_t noise = 1;
  for (size_t i = 0; i < frames; ++i) {
    noise = noise * 1664525 + 1013904223;
    if (i < 40 * block || i >= 60 * block)
      samples[i] = int32_t(noise >> 16) - 32768;
  }
  FLAC::Encoder::File encoder;
  encoder.set_channels(1);
  encoder.set_bits_per_sample(16);
  encoder.set_sample_rate(44100);
  encoder.set_blocksize(block);
  ASSERT_EQ(encoder.init(path.string()), FLAC__STREAM_ENCODER_INIT_STATUS_OK);
  ASSERT_TRUE(encoder.process_interleaved(samples.data(), frames));
  ASSERT_TRUE(encoder.finish());

  auto input = std::make_shared<CountedFile>(1, path.string());
  std::filesystem::remove(path);
  FlacStreamDecoder decoder(1, bufferSize);
  decoder.connectTo(input, FrameRange{start, frames, 44100});
  const auto pcm = container_test::drain(decoder);
  EXPECT_LE(input->seeks, 5u);
  ASSERT_EQ(pcm.size(), (frames - start) * 2);
  for (size_t i = start; i < frames; ++i) {
    int16_t sample;
    std::memcpy(&sample, &pcm[(i - start) * 2], sizeof(sample));
    ASSERT_EQ(sample, samples[i]) << i;
  }
}

TEST_F(FlacStreamDecoderTest, InvalidCueRangeFailsBeforeOutput) {
  for (FrameRange range :
       {FrameRange{1, 1, 44100}, FrameRange{7, 1, 44100},
        FrameRange{0, 44101, 44100}, FrameRange{0, 10, 48000}}) {
    FlacStreamDecoder track(1, bufferSize);
    track.connectTo(
        std::make_shared<FileInputNode>(1, testFile("tone440.flac")), range);
    EXPECT_TRUE(container_test::drain(track).empty());
    EXPECT_EQ(track.getState().state, AudioGraphNodeState::ERROR);
  }
}

TEST_F(FlacStreamDecoderTest, PlaysMonoSampleForSample) {
  const auto path = std::filesystem::temp_directory_path() /
                    ("kalinka-mono-" + std::to_string(getpid()) + ".flac");
  for (const unsigned bits : {16u, 24u}) {
    SCOPED_TRACE(bits);
    std::vector<int32_t> samples(9001);
    for (size_t i = 0; i < samples.size(); ++i)
      samples[i] = int32_t(uint32_t(i * 2654435761u)) >> (32 - bits);
    FLAC::Encoder::File encoder;
    encoder.set_channels(1);
    encoder.set_bits_per_sample(bits);
    encoder.set_sample_rate(48000);
    ASSERT_EQ(encoder.init(path.string()), FLAC__STREAM_ENCODER_INIT_STATUS_OK);
    ASSERT_TRUE(encoder.process_interleaved(samples.data(), samples.size()));
    ASSERT_TRUE(encoder.finish());

    FlacStreamDecoder decoder(1, bufferSize);
    decoder.connectTo(std::make_shared<FileInputNode>(1, path.string()));
    const auto pcm = container_test::drain(decoder);

    const auto info = decoder.getState().streamInfo;
    ASSERT_TRUE(info);
    EXPECT_EQ(info->format.channels, 1u);
    EXPECT_EQ(info->streamSize, samples.size());
    const size_t width = bits == 16 ? 2 : 4;
    ASSERT_EQ(pcm.size(), samples.size() * width);
    for (size_t i = 0; i < samples.size(); ++i) {
      uint32_t got = 0;
      std::memcpy(&got, pcm.data() + i * width, width);
      ASSERT_EQ(got, uint32_t(samples[i]) & ((1u << bits) - 1)) << i;
    }
  }
  std::filesystem::remove(path);
}

TEST_F(FlacStreamDecoderTest, connectTo) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  flacStreamDecoder->connectTo(inputNode);
}

TEST_F(FlacStreamDecoderTest, connectTo_nullptr) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  EXPECT_THROW(flacStreamDecoder->connectTo(nullptr), std::invalid_argument);
}

TEST_F(FlacStreamDecoderTest, disconnect) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  flacStreamDecoder->connectTo(inputNode);
  std::this_thread::sleep_for(std::chrono::milliseconds(500));
  flacStreamDecoder->disconnect(inputNode);
}

TEST_F(FlacStreamDecoderTest, read) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  flacStreamDecoder->connectTo(inputNode);
  uint8_t data[bufferSize];
  auto state =
      waitForStatus(*flacStreamDecoder, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo.has_value());
  EXPECT_EQ(state.streamInfo.value().streamType, StreamType::FRAMES);
  std::this_thread::sleep_for(std::chrono::milliseconds(1000));
  EXPECT_EQ(flacStreamDecoder->read(data, 100), 100);
  flacStreamDecoder->disconnect(inputNode);
}

TEST_F(FlacStreamDecoderTest, getStreamInfo) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  flacStreamDecoder->connectTo(inputNode);
  auto state =
      waitForStatus(*flacStreamDecoder, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo.has_value());
  auto audioInfo = state.streamInfo.value();
  EXPECT_EQ(audioInfo.format.sampleRate, 44100);
  EXPECT_EQ(audioInfo.format.channels, 2);
  EXPECT_EQ(audioInfo.format.bitsPerSample, 16);
  EXPECT_EQ(audioInfo.streamSize, 44100);
}

TEST_F(FlacStreamDecoderTest, getState) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  ASSERT_EQ(flacStreamDecoder->getState().state, AudioGraphNodeState::STOPPED);
  flacStreamDecoder->connectTo(inputNode);
  EXPECT_EQ(flacStreamDecoder->getState().state,
            AudioGraphNodeState::PREPARING);
  waitForStatus(*flacStreamDecoder, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(flacStreamDecoder->getState().state,
            AudioGraphNodeState::STREAMING);
  uint8_t data[1000];
  int totalSize = 0;
  int num = 0;
  do {
    flacStreamDecoder->waitForData();
    num = flacStreamDecoder->read(data, 1000);
    totalSize += num;
  } while (num > 0 && flacStreamDecoder->getState().state !=
                          AudioGraphNodeState::FINISHED);
  EXPECT_EQ(flacStreamDecoder->getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(totalSize, 44100 * 4);
  flacStreamDecoder->disconnect(inputNode);
  EXPECT_EQ(flacStreamDecoder->getState().state, AudioGraphNodeState::STOPPED);
}

TEST_F(FlacStreamDecoderTest, stream_error) {
  auto flacStreamDecoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  auto inputNode = std::make_shared<ErrorFakeNode>();
  flacStreamDecoder->connectTo(inputNode);
  std::this_thread::sleep_for(std::chrono::milliseconds(500));
  auto streamState = flacStreamDecoder->getState();
  EXPECT_EQ(streamState.state, AudioGraphNodeState::ERROR);
  EXPECT_EQ(streamState.error->message, "Fake error message");
}

// A decoder whose thread has already ended, here on a start offset past the
// end of the stream, must still answer a seek: the renderer asks from its
// only command thread, and an unanswered seek froze it for good.
TEST_F(FlacStreamDecoderTest, a_seek_once_decoded_to_the_end_never_finishes) {
  auto decoder = std::make_shared<FlacStreamDecoder>(1, 64 * 1024 * 1024);
  decoder->connectTo(
      std::make_shared<FileInputNode>(1, testFile("tone440.flac")));

  const auto seen = seekOnceDecodedToTheEnd(*decoder, 1000);

  EXPECT_EQ(std::count(seen.begin(), seen.end(), AudioGraphNodeState::FINISHED),
            0)
      << "a queued track would take over from a seek";
}

TEST_F(FlacStreamDecoderTest, a_seek_cut_short_by_another_lands_on_the_second) {
  using namespace std::chrono_literals;
  auto source = std::make_shared<StallingFileInput>(testFile("tone440.flac"));
  FlacStreamDecoder decoder(1, bufferSize);
  decoder.connectTo(source);
  ASSERT_EQ(waitForStatus(decoder, AudioGraphNodeState::STREAMING, 5s).state,
            AudioGraphNodeState::STREAMING);

  source->stall();
  ASSERT_EQ(decoder.seekTo(11025), 11025u) << "answered while its read stalls";
  ASSERT_TRUE(source->waitUntilStalled());
  constexpr size_t second = 22050;
  auto seeking = std::async(std::launch::async,
                            [&decoder] { return decoder.seekTo(second); });
  const bool answered = seeking.wait_for(1s) == std::future_status::ready;
  source->release();
  ASSERT_TRUE(answered) << "the second seek waited on the first's read";
  EXPECT_EQ(seeking.get(), second);

  EXPECT_EQ(container_test::drain(decoder).size(), (44100 - second) * 4);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
}

TEST_F(FlacStreamDecoderTest, seek_after_the_decoder_has_stopped_returns) {
  auto flacStreamDecoder =
      std::make_shared<FlacStreamDecoder>(1, bufferSize, 60000);
  auto inputNode = std::make_shared<FileInputNode>(1, testFile("tone440.flac"));
  flacStreamDecoder->connectTo(inputNode);
  waitForStatus(*flacStreamDecoder, AudioGraphNodeState::ERROR,
                std::chrono::milliseconds(2000));
  ASSERT_EQ(flacStreamDecoder->getState().state, AudioGraphNodeState::ERROR);

  EXPECT_TRUE(returnsWithin(
      [flacStreamDecoder] { flacStreamDecoder->seekTo(0); },
      std::chrono::milliseconds(2000)));
}

TEST_F(FlacStreamDecoderTest, plays_to_the_end_from_a_server_that_refuses_every_range) {
  LocalHttpServer server(testFile("tone440.flac"));
  auto source = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/refuses-ranges"), 2 * bufferSize, bufferSize);
  auto decoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  decoder->connectTo(source);
  uint8_t data[1000];
  size_t total = 0;
  while (decoder->waitForData() != 0) {
    total += decoder->read(data, sizeof(data));
  }

  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(total, 44100u * 4);
  decoder->disconnect(source);
}

TEST_F(FlacStreamDecoderTest, starts_before_a_live_producer_sends_the_rest) {
  std::ifstream file(testFile("tone440.flac"), std::ios::binary);
  const std::vector<uint8_t> flac(std::istreambuf_iterator<char>(file), {});
  const size_t prefix = 4096;
  ASSERT_GT(flac.size(), prefix);
  auto source = std::make_shared<LiveInputNode>(1 << 20);
  ASSERT_EQ(source->bytes.write(flac.data(), prefix), prefix);
  auto decoder = std::make_shared<FlacStreamDecoder>(1, bufferSize);
  decoder->connectTo(source);
  EXPECT_GE(decoder->waitForDataFor({}, std::chrono::seconds(1), 1024), 1024u);
  decoder->disconnect(source);
}

TEST_F(FlacStreamDecoderTest, UnknownLengthInheritsTheSourceBufferingPolicy) {
  std::ifstream file(testFile("tone440.flac"), std::ios::binary);
  std::vector<uint8_t> flac(std::istreambuf_iterator<char>(file), {});
  ASSERT_GT(flac.size(), 26u);
  // STREAMINFO's low 36 bits of bytes 18..25 hold total_samples; zero means
  // unknown length. Keep its sample rate, channel count and bit depth intact.
  flac[21] &= 0xf0;
  std::fill(flac.begin() + 22, flac.begin() + 26, 0);
  for (unsigned prebufferMs : {0u, 1000u}) {
    auto source = std::make_shared<LiveInputNode>(flac.size(), prebufferMs);
    source->bytes.write(flac.data(), flac.size());
    FlacStreamDecoder decoder(1, bufferSize);
    decoder.connectTo(source);
    const auto state = waitForStatus(decoder, AudioGraphNodeState::STREAMING,
                                     std::chrono::seconds(2));
    ASSERT_TRUE(state.streamInfo);
    EXPECT_EQ(state.streamInfo->streamSize, 0u);
    EXPECT_EQ(state.streamInfo->prebufferMs, prebufferMs);
    EXPECT_EQ(state.streamInfo->format.sampleRate, 44100u);
    decoder.disconnect(source);
  }
}

TEST_F(FlacStreamDecoderTest, UnknownLengthRefusesToSeekEvenOnASeekableSource) {
  std::ifstream file(testFile("tone440.flac"), std::ios::binary);
  std::vector<uint8_t> flac(std::istreambuf_iterator<char>(file), {});
  ASSERT_GT(flac.size(), 26u);
  flac[21] &= 0xf0;
  std::fill(flac.begin() + 22, flac.begin() + 26, 0);
  const auto path =
      std::filesystem::temp_directory_path() /
      ("kalinka-flac-unknown-length-" + std::to_string(getpid()) + ".flac");
  std::ofstream(path, std::ios::binary)
      .write(reinterpret_cast<const char *>(flac.data()), flac.size());

  auto source = std::make_shared<FileInputNode>(1, path.string());
  FlacStreamDecoder decoder(1, bufferSize);
  decoder.connectTo(source);
  ASSERT_EQ(waitForStatus(decoder, AudioGraphNodeState::STREAMING,
                          std::chrono::seconds(2))
                .state,
            AudioGraphNodeState::STREAMING);
  // Clamped to a length of zero, the seek would replay the track instead.
  EXPECT_EQ(decoder.seekTo(1000), size_t(-1));
  decoder.disconnect(source);
  std::filesystem::remove(path);
}
