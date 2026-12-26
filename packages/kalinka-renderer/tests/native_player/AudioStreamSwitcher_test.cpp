#include "AudioStreamSwitcher.h"
#include "SineWaveNode.h"

#include <algorithm>
#include <atomic>
#include <gtest/gtest.h>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#include "CountingNode.h"
#include "TestHelpers.h"

class WaitingNode : public AudioGraphOutputNode {
  bool done = false;

public:
  WaitingNode() = default;
  ~WaitingNode() { done = true; }

  virtual size_t read(void *data, size_t size) override { return 0; }

  virtual StreamState getState() override {
    return StreamState(AudioGraphNodeState::STREAMING);
  }

  virtual size_t waitForData(std::stop_token stopToken = std::stop_token(),
                             size_t size = 1) override {
    while (!done && !stopToken.stop_requested()) {
      std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
    return 0;
  }
  virtual size_t waitForDataFor(std::stop_token stopToken,
                                std::chrono::milliseconds timeout,
                                size_t size) override {
    while (!done && !stopToken.stop_requested() && timeout.count() > 0) {
      std::this_thread::sleep_for(std::chrono::milliseconds(100));
      timeout -= std::chrono::milliseconds(100);
    }
    return 0;
  }
};

class AudioStreamSwitcherTest : public ::testing::Test {
protected:
  std::shared_ptr<SineWaveNode> sineWaveNode440 =
      std::make_shared<SineWaveNode>(1, 440, 100);
  std::shared_ptr<SineWaveNode> sineWaveNode880 =
      std::make_shared<SineWaveNode>(1, 880, 50);
  std::shared_ptr<AudioStreamSwitcher> audioStreamSwitcher =
      std::make_shared<AudioStreamSwitcher>();

  bool isSineWaveValid(int frequency, int timeMs, const void *data) {
    bool result = true;
    for (int i = 0; i < 96 * timeMs; i++) {
      const auto value =
          floor(8192 * sin(2 * M_PI * static_cast<double>(frequency) *
                           floor(i / 2) / 48000.0));
      auto found = static_cast<const int16_t *>(data)[i];
      if (found != value) {
        result = false;
      }
    }
    return result;
  }
};

TEST_F(AudioStreamSwitcherTest, constructor_destructor) {}

TEST_F(AudioStreamSwitcherTest, connectTo) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  audioStreamSwitcher->connectTo(sineWaveNode880);

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::STREAMING);
}

TEST_F(AudioStreamSwitcherTest, connectTo_nullptr) {
  EXPECT_THROW(audioStreamSwitcher->connectTo(nullptr), std::runtime_error);
}

TEST_F(AudioStreamSwitcherTest, disconnect) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  audioStreamSwitcher->connectTo(sineWaveNode880);

  audioStreamSwitcher->disconnect(sineWaveNode440);
  audioStreamSwitcher->disconnect(sineWaveNode880);

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::FINISHED);
}

TEST_F(AudioStreamSwitcherTest, readStreamData) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  audioStreamSwitcher->connectTo(sineWaveNode880);

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);

  audioStreamSwitcher->acceptSourceChange();

  auto state =
      waitForStatus(*audioStreamSwitcher, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);

  StreamInfo sine440 = sineWaveNode440->getState().streamInfo.value();
  size_t stream440Size = sine440.streamSize * sine440.format.channels *
                         sine440.format.bitsPerSample / 8;

  StreamInfo sine880 = sineWaveNode880->getState().streamInfo.value();
  size_t stream880Size = sine880.streamSize * sine880.format.channels *
                         sine880.format.bitsPerSample / 8;

  std::vector<uint8_t> stream440(stream440Size + 1);
  std::vector<uint8_t> stream880(stream880Size + 1);

  EXPECT_EQ(audioStreamSwitcher->read(stream440.data(), stream440Size),
            stream440Size);

  EXPECT_TRUE(isSineWaveValid(440, 100, stream440.data()));

  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);

  audioStreamSwitcher->acceptSourceChange();

  EXPECT_EQ(audioStreamSwitcher->read(stream880.data(), stream880Size),
            stream880Size);

  EXPECT_TRUE(isSineWaveValid(880, 50, stream880.data()));

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::FINISHED);
}

TEST_F(AudioStreamSwitcherTest, waitForData) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  audioStreamSwitcher->connectTo(sineWaveNode880);

  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::STREAMING);

  StreamInfo sine440 = sineWaveNode440->getState().streamInfo.value();
  size_t stream440Size = sine440.streamSize * sine440.format.channels *
                         sine440.format.bitsPerSample / 8;

  StreamInfo sine880 = sineWaveNode880->getState().streamInfo.value();
  size_t stream880Size = sine880.streamSize * sine880.format.channels *
                         sine880.format.bitsPerSample / 8;

  std::vector<uint8_t> stream440(stream440Size + 1);

  EXPECT_EQ(
      audioStreamSwitcher->waitForData(std::stop_token(), stream440Size + 1),
      stream440Size);

  EXPECT_EQ(audioStreamSwitcher->read(stream440.data(), stream440Size),
            stream440Size);
  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();

  EXPECT_EQ(
      audioStreamSwitcher->waitForData(std::stop_token(), stream880Size + 1),
      stream880Size);
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::STREAMING);

  audioStreamSwitcher->disconnect(sineWaveNode440);
  audioStreamSwitcher->disconnect(sineWaveNode880);

  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::FINISHED);
}

TEST_F(AudioStreamSwitcherTest, manualSwitchStream) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::STREAMING);
  std::vector<uint8_t> buffer(100);
  EXPECT_EQ(audioStreamSwitcher->read(buffer.data(), buffer.size()),
            buffer.size());

  audioStreamSwitcher->connectTo(sineWaveNode880);
  audioStreamSwitcher->disconnect(sineWaveNode440);

  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();

  EXPECT_EQ(audioStreamSwitcher->read(buffer.data(), buffer.size()),
            buffer.size());
}

TEST_F(AudioStreamSwitcherTest, disconnectDuringWait) {
  std::shared_ptr<WaitingNode> waitingNode = std::make_shared<WaitingNode>();
  audioStreamSwitcher->connectTo(waitingNode);

  std::thread disconnectThread([&]() {
    std::this_thread::sleep_for(std::chrono::milliseconds(500));
    audioStreamSwitcher->disconnect(waitingNode);
  });

  EXPECT_EQ(audioStreamSwitcher->waitForData(std::stop_token(), 1), 0);
  disconnectThread.join();
}

TEST_F(AudioStreamSwitcherTest, connect_after_finished) {
  audioStreamSwitcher->connectTo(sineWaveNode440);
  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::STREAMING);
  std::vector<uint8_t> buffer(100);

  while (audioStreamSwitcher->getState().state ==
         AudioGraphNodeState::STREAMING) {
    audioStreamSwitcher->read(buffer.data(), buffer.size());
  }
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::FINISHED);

  audioStreamSwitcher->connectTo(sineWaveNode880);

  ASSERT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::SOURCE_CHANGED);
  audioStreamSwitcher->acceptSourceChange();

  while (audioStreamSwitcher->getState().state ==
         AudioGraphNodeState::STREAMING) {
    audioStreamSwitcher->read(buffer.data(), buffer.size());
  }
  EXPECT_EQ(audioStreamSwitcher->getState().state,
            AudioGraphNodeState::FINISHED);
}
namespace {
/// Left samples of up to @p frames frames, read in one call.
std::vector<int32_t> readLeft(AudioGraphOutputNode &node, size_t frames) {
  std::vector<int32_t> buffer(frames * 2);
  const size_t bytes = node.read(buffer.data(), buffer.size() * 4);
  std::vector<int32_t> left;
  for (size_t i = 0; i < bytes / 8; ++i) {
    left.push_back(buffer[2 * i]);
  }
  return left;
}

/// Knows how many state callbacks are still hooked to it.
class HookCountingNode : public CountingNode {
public:
  HookCountingNode(StreamId id, int32_t base, size_t frames)
      : AudioGraphNode(id), CountingNode(id, base, frames) {}

  int onStateChange(
      std::function<bool(AudioGraphNode *, StreamState)> callback) override {
    auto hooked = std::make_shared<std::atomic<bool>>(true);
    auto registering = std::make_shared<std::atomic<bool>>(true);
    const int id = CountingNode::onStateChange(
        [callback, hooked, registering](AudioGraphNode *node,
                                        StreamState state) {
          const bool keep = callback(node, state);
          // The node ignores what the call made on registering returns.
          if (!keep && !*registering) {
            *hooked = false;
          }
          return keep;
        });
    *registering = false;
    std::lock_guard lock(hooksMutex);
    hooks[id] = hooked;
    return id;
  }

  void removeStateChangeCallback(int id) override {
    CountingNode::removeStateChangeCallback(id);
    std::lock_guard lock(hooksMutex);
    if (auto it = hooks.find(id); it != hooks.end()) {
      *it->second = false;
    }
  }

  size_t hooked() {
    std::lock_guard lock(hooksMutex);
    return std::count_if(hooks.begin(), hooks.end(),
                         [](const auto &hook) { return bool(*hook.second); });
  }

private:
  std::mutex hooksMutex;
  std::map<int, std::shared_ptr<std::atomic<bool>>> hooks;
};

TEST(AudioStreamSwitcherTestCase, UnwindingDetachesCurrentAndRetiredInputs) {
  auto first = std::make_shared<HookCountingNode>(1, 0, 3);
  auto second = std::make_shared<HookCountingNode>(2, 3, 2);
  auto attach = [&] {
    AudioStreamSwitcher inputs;
    EXPECT_FALSE(inputs.canSeek());
    inputs.connectTo(first);
    inputs.acceptSourceChange();
    EXPECT_EQ(readLeft(inputs, 3).size(), 3u);
    inputs.connectTo(second);
    inputs.acceptSourceChange();
    EXPECT_TRUE(inputs.canSeek());
    EXPECT_EQ(inputs.seekTo(1), 1u);
    throw std::runtime_error("Cancelled open");
  };
  EXPECT_THROW(attach(), std::runtime_error);
  EXPECT_EQ(first->hooked(), 0u);
  EXPECT_EQ(second->hooked(), 0u);
}

TEST(AudioStreamSwitcherTestCase, CommittedSuccessorReleasesTheRetiredDecoder) {
  AudioStreamSwitcher inputs;
  auto first = std::make_shared<HookCountingNode>(1, 0, 3);
  auto next = std::make_shared<HookCountingNode>(2, 3, 2);
  inputs.connectTo(first);
  inputs.acceptSourceChange();
  EXPECT_EQ(readLeft(inputs, 8), (std::vector<int32_t>{1, 2, 3}));
  ASSERT_EQ(inputs.getState().state, AudioGraphNodeState::FINISHED);
  inputs.connectTo(next);
  inputs.disconnect(first);
  EXPECT_EQ(first->hooked(), 0u);
  EXPECT_EQ(inputs.getState().state, AudioGraphNodeState::SOURCE_CHANGED);
  EXPECT_EQ(inputs.getState().streamId, 2u);
  inputs.acceptSourceChange();
  EXPECT_EQ(readLeft(inputs, 8), (std::vector<int32_t>{4, 5}));
  inputs.disconnect(next);
  EXPECT_EQ(next->hooked(), 0u);
}

/// Two queued streams, the first played out and the second begun.
class AudioStreamSwitcherSeekTest : public ::testing::Test {
protected:
  std::shared_ptr<AudioStreamSwitcher> switcher =
      std::make_shared<AudioStreamSwitcher>();
  std::shared_ptr<CountingNode> first =
      std::make_shared<CountingNode>(1, 1000000, 1000);

  std::shared_ptr<CountingNode> playFirstThenBegin(CountingNode::Options next) {
    auto second = std::make_shared<CountingNode>(2, 2000000, 1000, next);
    switcher->connectTo(first);
    switcher->connectTo(second);
    switcher->acceptSourceChange();
    EXPECT_EQ(readLeft(*switcher, 1000), first->values(0, 1000));
    EXPECT_EQ(switcher->getState().state, AudioGraphNodeState::SOURCE_CHANGED);
    switcher->acceptSourceChange();
    EXPECT_EQ(readLeft(*switcher, 300),
              second->values(next.first, next.first + 300));
    return second;
  }
};
} // namespace

TEST_F(AudioStreamSwitcherSeekTest,
       AFinishedStreamPlaysAgainAndTheNextStartsOver) {
  auto second = playFirstThenBegin({});

  EXPECT_EQ(switcher->seekStream(1, 600), 600u);
  EXPECT_EQ(switcher->getState().state, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(switcher->getState().streamId, std::optional<StreamId>(1));
  EXPECT_EQ(switcher->streamReadPosition(), std::optional<long>(600));
  EXPECT_EQ(readLeft(*switcher, 1000), first->values(600, 1000));

  ASSERT_EQ(switcher->getState().state, AudioGraphNodeState::SOURCE_CHANGED);
  EXPECT_EQ(switcher->getState().streamId, std::optional<StreamId>(2));
  switcher->acceptSourceChange();
  EXPECT_EQ(readLeft(*switcher, 1000), second->values(0, 1000));
}

TEST_F(AudioStreamSwitcherSeekTest, CannotReplayAPartlyConsumedOneShotReader) {
  class OneShot final : public CountingNode {
  public:
    OneShot() : AudioGraphNode(2), CountingNode(2, 0, 1000) {}
    bool canSeek() const override { return false; }
    size_t seekTo(size_t) override { return size_t(-1); }
  };
  auto next = std::make_shared<OneShot>();
  switcher->connectTo(first);
  switcher->connectTo(next);
  switcher->acceptSourceChange();
  ASSERT_EQ(readLeft(*switcher, 1000).size(), 1000u);
  switcher->acceptSourceChange();
  ASSERT_EQ(readLeft(*switcher, 3).size(), 3u);
  ASSERT_EQ(switcher->seekStream(1, 990), 990u);
  EXPECT_EQ(readLeft(*switcher, 10), first->values(990, 1000));
  EXPECT_EQ(switcher->getState().state, AudioGraphNodeState::FINISHED);

  auto fresh = std::make_shared<OneShot>();
  switcher->connectTo(fresh);
  switcher->acceptSourceChange();
  EXPECT_EQ(readLeft(*switcher, 10), fresh->values(0, 10));
}

TEST_F(AudioStreamSwitcherSeekTest, TheNextStartsOverWhereItFirstBegan) {
  auto second = playFirstThenBegin({.first = 200});

  ASSERT_EQ(switcher->seekStream(1, 900), 900u);
  EXPECT_EQ(readLeft(*switcher, 1000), first->values(900, 1000));
  switcher->acceptSourceChange();
  EXPECT_EQ(readLeft(*switcher, 1000), second->values(200, 1000));
}

TEST_F(AudioStreamSwitcherSeekTest, ASeekBeforeTheNextIsTakenKeepsItQueued) {
  auto second = std::make_shared<CountingNode>(2, 2000000, 1000);
  switcher->connectTo(first);
  switcher->connectTo(second);
  switcher->acceptSourceChange();
  ASSERT_EQ(readLeft(*switcher, 1000).size(), 1000u);
  ASSERT_EQ(switcher->getState().state, AudioGraphNodeState::SOURCE_CHANGED);

  EXPECT_EQ(switcher->seekStream(1, 500), 500u);
  EXPECT_EQ(switcher->getState().state, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(readLeft(*switcher, 1000), first->values(500, 1000));
  switcher->acceptSourceChange();
  EXPECT_EQ(readLeft(*switcher, 1000), second->values(0, 1000));
}

TEST_F(AudioStreamSwitcherSeekTest, TheCurrentStreamIsSeekedInPlace) {
  auto second = playFirstThenBegin({});

  EXPECT_EQ(switcher->seekStream(2, 100), 100u);
  EXPECT_EQ(switcher->getState().streamId, std::optional<StreamId>(2));
  EXPECT_EQ(readLeft(*switcher, 1000), second->values(100, 1000));
}

TEST_F(AudioStreamSwitcherSeekTest, AStreamItDoesNotHoldIsRefused) {
  auto second = playFirstThenBegin({});

  EXPECT_EQ(switcher->seekStream(7, 100), size_t(-1));
  EXPECT_EQ(switcher->getState().streamId, std::optional<StreamId>(2));
  EXPECT_EQ(readLeft(*switcher, 100), second->values(300, 400));
}

TEST_F(AudioStreamSwitcherSeekTest, ADisconnectedStreamIsForgotten) {
  playFirstThenBegin({});

  switcher->disconnect(first);
  EXPECT_EQ(switcher->seekStream(1, 100), size_t(-1));
}

TEST_F(AudioStreamSwitcherSeekTest, OfAStreamQueuedTwiceTheLatestIsSeeked) {
  auto again = std::make_shared<CountingNode>(1, 3000000, 1000);
  auto last = std::make_shared<CountingNode>(2, 2000000, 1000);
  switcher->connectTo(first);
  switcher->connectTo(again);
  switcher->connectTo(last);
  for (const size_t frames : {1000u, 1000u, 300u}) {
    switcher->acceptSourceChange();
    ASSERT_EQ(readLeft(*switcher, frames).size(), frames);
  }

  EXPECT_EQ(switcher->seekStream(1, 600), 600u);
  EXPECT_EQ(readLeft(*switcher, 1000), again->values(600, 1000));
}

TEST_F(AudioStreamSwitcherSeekTest, AStreamSeekedToItsEndIsLeftUnhooked) {
  auto hooked = std::make_shared<HookCountingNode>(1, 1000000, 1000);
  first = hooked;
  auto second = playFirstThenBegin({});

  EXPECT_EQ(switcher->seekStream(1, 1000), 1000u);
  EXPECT_EQ(hooked->hooked(), 0u);
  ASSERT_EQ(switcher->getState().state, AudioGraphNodeState::SOURCE_CHANGED);
  EXPECT_EQ(switcher->getState().streamId, std::optional<StreamId>(2));
  switcher->acceptSourceChange();
  EXPECT_EQ(readLeft(*switcher, 1000), second->values(0, 1000));
}

namespace {
/// Asks the switcher for its lock from another thread whenever it is queried.
class LockProbingNode : public CountingNode {
public:
  LockProbingNode(StreamId id, int32_t base, size_t frames)
      : AudioGraphNode(id), CountingNode(id, base, frames) {}

  std::weak_ptr<AudioStreamSwitcher> switcher;
  mutable std::atomic<bool> queriedUnderLock = false;

  std::optional<uint64_t> liveSourceFrame() const override {
    probe();
    return std::nullopt;
  }

  std::optional<long> streamReadPosition() const override {
    probe();
    return CountingNode::streamReadPosition();
  }

  /// Waits out every probe, as one still blocked outlives the call it probed.
  void joinProbes() {
    std::lock_guard lock(probesMutex);
    for (auto &probe : probes) {
      probe.join();
    }
    probes.clear();
  }

private:
  void probe() const {
    const auto held = switcher.lock();
    if (!held) {
      return;
    }
    auto taken = std::make_shared<std::promise<void>>();
    auto done = taken->get_future();
    // A stream it does not hold: the call only takes and releases the lock.
    std::lock_guard lock(probesMutex);
    probes.emplace_back([held, taken] {
      held->seekStream(99, 0);
      taken->set_value();
    });
    if (done.wait_for(std::chrono::seconds(1)) != std::future_status::ready) {
      queriedUnderLock = true;
    }
  }

  mutable std::mutex probesMutex;
  mutable std::vector<std::thread> probes;
};
} // namespace

TEST(AudioStreamSwitcherLockTest, ItsSourceIsQueriedOutsideItsLock) {
  auto switcher = std::make_shared<AudioStreamSwitcher>();
  auto node = std::make_shared<LockProbingNode>(1, 1000000, 1000);
  node->switcher = switcher;
  switcher->connectTo(node);
  switcher->acceptSourceChange();

  switcher->liveSourceFrame();
  switcher->streamReadPosition();
  EXPECT_EQ(readLeft(*switcher, 10).size(), 10u);

  node->joinProbes();
  EXPECT_FALSE(node->queriedUnderLock);
}
