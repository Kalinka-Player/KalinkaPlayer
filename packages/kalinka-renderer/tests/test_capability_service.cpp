#include <gtest/gtest.h>

#include <memory>
#include <vector>

#include "capabilities/CapabilityService.h"
#include "fakes.h"

namespace renderer_pb = kalinka::renderer::v1;

namespace {

class RecordingListener : public CapabilityListener {
public:
  std::vector<bool> told;

  void onCapabilitiesChanged(
      const renderer_pb::Capabilities &capabilities) override {
    told.push_back(capabilities.dsd());
  }
};

/// Says when the storage it handed out is given back.
template <typename T> struct FreeingAllocator {
  using value_type = T;
  bool *freed;

  template <typename U>
  FreeingAllocator(const FreeingAllocator<U> &other) : freed(other.freed) {}
  explicit FreeingAllocator(bool *freed) : freed(freed) {}

  T *allocate(std::size_t n) { return std::allocator<T>{}.allocate(n); }
  void deallocate(T *p, std::size_t n) {
    *freed = true;
    std::allocator<T>{}.deallocate(p, n);
  }
  bool operator==(const FreeingAllocator &) const = default;
};

class FakeCardSource : public CapabilitySource {
public:
  bool present = true;

  void fillCapabilities(renderer_pb::Capabilities &out) const override {
    out.mutable_output_device()->set_card_id("AUDIO");
    out.mutable_output_device()->set_present(present);
  }
};

}  // namespace

class CapabilityServiceTest : public ::testing::Test {
protected:
  std::shared_ptr<FakeCapabilitySource> source =
      std::make_shared<FakeCapabilitySource>();
  CapabilityService service{{source}};
};

TEST_F(CapabilityServiceTest, TheAnswerIsWhatTheSourceSaysNow) {
  EXPECT_FALSE(service.current().dsd());
  source->dsd = true;
  EXPECT_TRUE(service.current().dsd());
}

TEST_F(CapabilityServiceTest, EveryListenerIsToldOfAChangeOnce) {
  auto first = std::make_shared<RecordingListener>();
  auto second = std::make_shared<RecordingListener>();
  service.addListener(first);
  service.addListener(second);

  service.refresh();
  source->dsd = true;
  service.refresh();
  service.refresh();

  EXPECT_EQ(first->told, std::vector<bool>{true});
  EXPECT_EQ(second->told, std::vector<bool>{true});
}

TEST_F(CapabilityServiceTest, TheAnswerAtStartIsNotAChange) {
  source->dsd = true;
  CapabilityService started{{source}};
  auto listener = std::make_shared<RecordingListener>();
  started.addListener(listener);

  started.refresh();

  EXPECT_TRUE(listener->told.empty());
}

TEST_F(CapabilityServiceTest, AListenerThatIsGoneIsNotKeptAlive) {
  auto gone = std::make_shared<RecordingListener>();
  auto staying = std::make_shared<RecordingListener>();
  service.addListener(gone);
  service.addListener(staying);
  const std::weak_ptr<RecordingListener> watched = gone;
  gone.reset();

  source->dsd = true;
  service.refresh();

  EXPECT_TRUE(watched.expired());
  EXPECT_EQ(staying->told, std::vector<bool>{true});
}

TEST_F(CapabilityServiceTest, AListenerThatIsGoneIsFreedWithoutAChange) {
  bool freed = false;
  auto gone = std::allocate_shared<RecordingListener>(
      FreeingAllocator<RecordingListener>{&freed});
  service.addListener(gone);
  gone.reset();
  ASSERT_FALSE(freed);

  service.addListener(std::make_shared<RecordingListener>());

  EXPECT_TRUE(freed);
}

TEST(CapabilityServiceSources, EachSourceStatesItsOwnPart) {
  auto player = std::make_shared<FakeCapabilitySource>();
  auto card = std::make_shared<FakeCardSource>();
  CapabilityService service{{player, card}};
  player->dsd = true;
  card->present = false;

  const renderer_pb::Capabilities capabilities = service.current();

  EXPECT_TRUE(capabilities.dsd());
  EXPECT_EQ(capabilities.output_device().card_id(), "AUDIO");
  EXPECT_FALSE(capabilities.output_device().present());
}

TEST(CapabilityServiceSources, AChangeFromAnySourceIsTold) {
  auto player = std::make_shared<FakeCapabilitySource>();
  auto card = std::make_shared<FakeCardSource>();
  CapabilityService service{{player, card}};
  auto listener = std::make_shared<RecordingListener>();
  service.addListener(listener);

  card->present = false;
  service.refresh();

  EXPECT_EQ(listener->told.size(), 1u);
}

TEST(CapabilityServiceSources, UnchangedFirHistoryIsNotAChange) {
  class Filter final : public CapabilitySource {
  public:
    uint32_t taps = 33;
    void fillCapabilities(renderer_pb::Capabilities &out) const override {
      for (uint32_t rate = 44100; rate <= 44100 * 16; rate *= 2)
        (*out.mutable_music_history_by_rate())[rate] = taps - 1;
    }
  };
  auto filter = std::make_shared<Filter>();
  CapabilityService service{{filter}};
  auto listener = std::make_shared<RecordingListener>();
  service.addListener(listener);
  for (int i = 0; i < 10; ++i)
    service.refresh();
  EXPECT_TRUE(listener->told.empty());
  ++filter->taps;
  service.refresh();
  service.refresh();
  EXPECT_EQ(listener->told.size(), 1u);
}
