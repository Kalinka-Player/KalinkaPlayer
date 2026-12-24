#include "BufferedStreamDecoder.h"

#include <gtest/gtest.h>

#include <array>
#include <atomic>
#include <future>
#include <memory>
#include <optional>
#include <span>
#include <thread>
#include <vector>

namespace {
using namespace std::chrono_literals;

constexpr unsigned RATE = 1000;
constexpr uint16_t TOTAL_FRAMES = 300;

/// What a FakeDecoder's hooks saw, kept past the decoder's lifetime.
struct Calls {
  std::atomic<int> closed{0};
  std::atomic<long> lastSeek{-1};
};

/// 16-bit mono frames whose samples count up from 0, a few per block.
class FakeDecoder final : public BufferedStreamDecoder {
public:
  FakeDecoder(std::shared_ptr<Calls> calls, size_t startOffsetMs = 0,
              bool seekable = true, std::optional<uint16_t> failAt = {})
      : AudioGraphNode(1), BufferedStreamDecoder(64, startOffsetMs),
        calls(std::move(calls)), seekable(seekable), failAt(failAt) {
    start();
  }
  ~FakeDecoder() override { stop(); }

  bool canSeek() const override { return seekable; }
  void halt() { stop(); }

  /// A seek to this frame answers, then reads on until a later seek or
  /// shutdown cuts it, as a decoder library seeking through its input does.
  std::atomic<long> stallSeekAt{-1};

private:
  const std::shared_ptr<Calls> calls;
  const bool seekable;
  const std::optional<uint16_t> failAt;
  uint16_t next = 0;

  std::string name() const override { return "Fake"; }
  StreamInfo open() override {
    return {{RATE, 1, 16, PCM16_LE}, StreamType::FRAMES, TOTAL_FRAMES};
  }
  bool decodeNext() override {
    if (next == TOTAL_FRAMES)
      return false;
    if (failAt && next >= *failAt)
      throw SourceFailed{{StreamErrorSource::HTTP_STREAM, "Source went away"}};
    std::array<uint8_t, 14> block;
    size_t size = 0;
    for (; size < block.size() && next < TOTAL_FRAMES; ++next) {
      block[size++] = next & 0xff;
      block[size++] = next >> 8;
    }
    write(std::span(block.data(), size));
    return true;
  }
  void seekSource(uint64_t frame) override {
    if (long(frame) == stallSeekAt)
      answerSeek();
    while (long(frame) == stallSeekAt) {
      checkInterrupted();
      std::this_thread::sleep_for(1ms);
    }
    calls->lastSeek = long(frame);
    next = uint16_t(frame);
  }
  void close() override { ++calls->closed; }
};

/// Stereo 16-bit frames written split: a frame and a half, then the rest
/// once released.
class SplitFrameDecoder final : public BufferedStreamDecoder {
public:
  SplitFrameDecoder() : AudioGraphNode(1), BufferedStreamDecoder(64, 0) {
    start();
  }
  ~SplitFrameDecoder() override { stop(); }

  std::atomic<bool> released{false};

private:
  const std::array<uint8_t, 8> frames{1, 2, 3, 4, 5, 6, 7, 8};
  int blocks = 0;

  std::string name() const override { return "Split"; }
  StreamInfo open() override {
    return {{RATE, 2, 16, PCM16_LE}, StreamType::FRAMES, 2};
  }
  bool decodeNext() override {
    switch (blocks++) {
    case 0:
      write(std::span(frames).first(6));
      return true;
    case 1:
      while (!released) {
        checkInterrupted();
        std::this_thread::sleep_for(1ms);
      }
      write(std::span(frames).subspan(6));
      return true;
    default:
      return false;
    }
  }
  void seekSource(uint64_t) override {}
};

/// A block of silence, then the end, which it counts so a reader can take the
/// block just as the worker marks the end; a seek plays it again.
class EndingDecoder final : public BufferedStreamDecoder {
public:
  static constexpr uint16_t FRAMES = 4;

  EndingDecoder() : AudioGraphNode(1), BufferedStreamDecoder(64, 0) {
    start();
  }
  ~EndingDecoder() override { stop(); }

  std::atomic<int> endings{0};

private:
  bool written = false;

  std::string name() const override { return "Ending"; }
  StreamInfo open() override {
    return {{RATE, 1, 16, PCM16_LE}, StreamType::FRAMES, FRAMES};
  }
  bool decodeNext() override {
    if (written) {
      ++endings;
      return false;
    }
    write(std::array<uint8_t, FRAMES * 2>{});
    written = true;
    return true;
  }
  void seekSource(uint64_t) override { written = false; }
};

std::vector<uint16_t> drain(BufferedStreamDecoder &node) {
  std::vector<uint16_t> samples;
  std::array<uint8_t, 33> data;
  const auto deadline = std::chrono::steady_clock::now() + 3s;
  while (std::chrono::steady_clock::now() < deadline) {
    const auto state = node.getState().state;
    if (state == AudioGraphNodeState::ERROR ||
        state == AudioGraphNodeState::FINISHED)
      break;
    if (!node.waitForDataFor({}, 10ms, 1))
      continue;
    const auto count = node.read(data.data(), data.size());
    for (size_t i = 0; i + 1 < count; i += 2)
      samples.push_back(data[i] | data[i + 1] << 8);
  }
  return samples;
}

std::vector<uint16_t> countFrom(uint16_t first) {
  std::vector<uint16_t> samples;
  for (auto sample = first; sample < TOTAL_FRAMES; ++sample)
    samples.push_back(sample);
  return samples;
}

void waitStreaming(BufferedStreamDecoder &node) {
  const auto deadline = std::chrono::steady_clock::now() + 2s;
  while (node.getState().state == AudioGraphNodeState::PREPARING &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(1ms);
}
} // namespace

TEST(BufferedStreamDecoder, PlaysWholeFramesUntilTheSourceEnds) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  EXPECT_EQ(drain(node), countFrom(0));
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(node.streamReadPosition(), long(TOTAL_FRAMES));
}

TEST(BufferedStreamDecoder, ClosesTheSourceOnceTheWorkerStops) {
  auto calls = std::make_shared<Calls>();
  {
    FakeDecoder node(calls);
    drain(node);
    EXPECT_EQ(calls->closed, 0);
  }
  EXPECT_EQ(calls->closed, 1);
  {
    FakeDecoder failing(calls, 0, true, 10);
    drain(failing);
  }
  EXPECT_EQ(calls->closed, 2);
}

TEST(BufferedStreamDecoder, AStoppedDecoderSaysSo) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  waitStreaming(node);
  node.halt();
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::STOPPED);
}

TEST(BufferedStreamDecoder, AStoppedDecoderKeepsItsError) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder failing(calls, 0, true, 10);
  drain(failing);
  failing.halt();
  EXPECT_EQ(failing.getState().state, AudioGraphNodeState::ERROR);
}

TEST(BufferedStreamDecoder, StartOffsetSeeksTheSource) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls, 50);
  EXPECT_EQ(drain(node), countFrom(50));
  EXPECT_EQ(calls->lastSeek, 50);
}

TEST(BufferedStreamDecoder, SeekRestartsFromTheRequestedFrame) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  waitStreaming(node);
  ASSERT_EQ(node.seekTo(120), 120u);
  EXPECT_EQ(node.streamReadPosition(), 120);
  EXPECT_EQ(drain(node), countFrom(120));
}

TEST(BufferedStreamDecoder, ASeekAnsweredBeforeItsSourceMovesCanBeCutShort) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  waitStreaming(node);
  node.stallSeekAt = 100;

  auto first =
      std::async(std::launch::async, [&node] { return node.seekTo(100); });
  const bool answered = first.wait_for(1s) == std::future_status::ready;
  if (!answered)
    node.halt(); // Stopping answers it, so a failure cannot hang the test.
  ASSERT_TRUE(answered) << "the seek waited for a source that had not moved";
  EXPECT_EQ(first.get(), 100u);
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::PREPARING);

  EXPECT_EQ(node.seekTo(200), 200u);
  EXPECT_EQ(drain(node), countFrom(200));
}

TEST(BufferedStreamDecoder, ASeekToTheEndFinishesWithNothingRead) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  waitStreaming(node);
  ASSERT_EQ(node.seekTo(TOTAL_FRAMES), size_t(TOTAL_FRAMES));

  const auto deadline = std::chrono::steady_clock::now() + 1s;
  while (node.getState().state != AudioGraphNodeState::FINISHED &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(1ms);
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::FINISHED);
}

TEST(BufferedStreamDecoder, SeekPastTheEndFinishes) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls);
  waitStreaming(node);
  EXPECT_TRUE(node.canSeek());
  ASSERT_EQ(node.seekTo(TOTAL_FRAMES + 50), size_t(TOTAL_FRAMES));
  EXPECT_TRUE(drain(node).empty());
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::FINISHED);
}

TEST(BufferedStreamDecoder, AnUnseekableSourceRefusesSeeksAndOffsets) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls, 0, false);
  waitStreaming(node);
  EXPECT_FALSE(node.canSeek());
  EXPECT_EQ(node.seekTo(10), size_t(-1));
  EXPECT_EQ(drain(node), countFrom(0));

  FakeDecoder offset(calls, 10, false);
  drain(offset);
  ASSERT_TRUE(offset.getState().error);
  EXPECT_EQ(offset.getState().error->message,
            "Fake start offset requires a seekable stream");
  EXPECT_EQ(calls->lastSeek, -1);
}

TEST(BufferedStreamDecoder, ASourceFailureCarriesTheSourceError) {
  auto calls = std::make_shared<Calls>();
  FakeDecoder node(calls, 0, true, 100);
  drain(node);
  const auto state = node.getState();
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->source, StreamErrorSource::HTTP_STREAM);
  EXPECT_EQ(state.error->message, "Source went away");
  EXPECT_EQ(node.seekTo(0), size_t(-1));
}

// The race is nanoseconds wide, so this replays the ending until it lines up.
TEST(BufferedStreamDecoder, FinishesAtTheLastFrameWhenTheEndMeetsARead) {
  EndingDecoder node;
  std::array<uint8_t, EndingDecoder::FRAMES * 2> data;
  for (int round = 1; round <= 20000; ++round) {
    if (round > 1)
      ASSERT_EQ(node.seekTo(0), 0u);
    const auto deadline = std::chrono::steady_clock::now() + 1s;
    while (node.endings < round &&
           std::chrono::steady_clock::now() < deadline) {
    }
    ASSERT_EQ(node.read(data.data(), data.size()), data.size());
    while (node.getState().state != AudioGraphNodeState::FINISHED &&
           std::chrono::steady_clock::now() < deadline) {
    }
    const auto state = node.getState();
    ASSERT_EQ(state.state, AudioGraphNodeState::FINISHED) << "round " << round;
    ASSERT_EQ(state.position, EndingDecoder::FRAMES) << "round " << round;
  }
}

TEST(BufferedStreamDecoder, AFrameHalfWrittenIsHeldBackUntilItIsWhole) {
  SplitFrameDecoder node;
  ASSERT_EQ(node.waitForDataFor({}, 2s, 6), 6u);
  std::array<uint8_t, 8> data{};
  EXPECT_EQ(node.read(data.data(), data.size()), 4u);
  EXPECT_EQ(node.read(data.data(), data.size()), 0u);
  node.released = true;
  ASSERT_EQ(node.waitForDataFor({}, 2s, 4), 4u);
  EXPECT_EQ(node.read(data.data() + 4, 4), 4u);
  EXPECT_EQ(data, (std::array<uint8_t, 8>{1, 2, 3, 4, 5, 6, 7, 8}));
}
