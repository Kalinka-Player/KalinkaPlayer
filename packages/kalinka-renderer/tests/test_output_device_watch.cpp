#include <gtest/gtest.h>
#include <unistd.h>

#include <boost/asio/io_context.hpp>

#include <chrono>
#include <filesystem>
#include <fstream>
#include <memory>
#include <sstream>
#include <string>

#include "capabilities/OutputDeviceWatch.h"

namespace fs = std::filesystem;
namespace renderer_pb = kalinka::renderer::v1;
using namespace std::chrono_literals;

namespace {

constexpr const char *kSmslPlugged =
    " 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0\n"
    "                      vc4-hdmi-0\n"
    " 1 [AUDIO          ]: USB-Audio - SMSL USB AUDIO\n"
    "                      SMSL SMSL USB AUDIO at usb-xhci-hcd.1-1, high speed\n";

constexpr const char *kSmslGone =
    " 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0\n"
    "                      vc4-hdmi-0\n";

std::optional<std::string> nameIn(const std::string &cards,
                                  const std::string &card) {
  std::istringstream list(cards);
  return soundCardName(list, card);
}

class OutputDeviceWatchTest : public ::testing::Test {
protected:
  void SetUp() override {
    dir_ = fs::temp_directory_path() /
           ("kalinka-card-watch-test-" + std::to_string(::getpid()));
    fs::create_directories(dir_);
    cards_ = dir_ / "cards";
  }
  void TearDown() override {
    std::error_code ec;
    fs::remove_all(dir_, ec);
  }

  void writeCards(const std::string &text) const {
    std::ofstream(cards_, std::ios::trunc) << text;
  }

  std::shared_ptr<OutputDeviceWatch>
  watch(std::chrono::milliseconds interval = 2s) {
    return std::make_shared<OutputDeviceWatch>(
        ioc_, [this] { return device_; }, cards_, interval);
  }

  static std::optional<renderer_pb::OutputDevice>
  stated(const OutputDeviceWatch &watch) {
    renderer_pb::Capabilities capabilities;
    watch.fillCapabilities(capabilities);
    if (!capabilities.has_output_device())
      return std::nullopt;
    return capabilities.output_device();
  }

  boost::asio::io_context ioc_;
  fs::path dir_;
  fs::path cards_;
  std::string device_ = "hw:CARD=AUDIO,DEV=0";
};

} // namespace

TEST(SoundCardOf, ReadsTheCardOfACardName) {
  EXPECT_EQ(soundCardOf("hw:CARD=AUDIO,DEV=0"), "AUDIO");
  EXPECT_EQ(soundCardOf("plughw:CARD=AUDIO,DEV=0"), "AUDIO");
  EXPECT_EQ(soundCardOf("hdmi:CARD=vc4hdmi0,DEV=0"), "vc4hdmi0");
  EXPECT_EQ(soundCardOf("hw:DEV=0,CARD=\"AUDIO\""), "AUDIO");
}

TEST(SoundCardOf, ReadsTheCardOfAPositionalName) {
  EXPECT_EQ(soundCardOf("hw:1,0"), "1");
  EXPECT_EQ(soundCardOf("plughw:AUDIO"), "AUDIO");
  EXPECT_EQ(soundCardOf("hdmi:0"), "0");
}

TEST(SoundCardOf, FindsNoCardWhereTheNameReachesNone) {
  EXPECT_EQ(soundCardOf("default"), std::nullopt);
  EXPECT_EQ(soundCardOf("pipewire"), std::nullopt);
  EXPECT_EQ(soundCardOf("null"), std::nullopt);
  EXPECT_EQ(soundCardOf("hw:CARD="), std::nullopt);
  EXPECT_EQ(soundCardOf("hw:"), std::nullopt);
  // Not every plugin's first argument is a card.
  EXPECT_EQ(soundCardOf("pulse:server"), std::nullopt);
}

TEST(SoundCardName, NamesACardByItsIdOrIndex) {
  EXPECT_EQ(nameIn(kSmslPlugged, "AUDIO"), "SMSL USB AUDIO");
  EXPECT_EQ(nameIn(kSmslPlugged, "1"), "SMSL USB AUDIO");
  EXPECT_EQ(nameIn(kSmslPlugged, "vc4hdmi0"), "vc4-hdmi-0");
}

TEST(SoundCardName, FindsNothingForACardThatIsNotListed) {
  EXPECT_EQ(nameIn(kSmslGone, "AUDIO"), std::nullopt);
  EXPECT_EQ(nameIn("--- no soundcards ---\n", "AUDIO"), std::nullopt);
  // The long name's line is no card of its own.
  EXPECT_EQ(nameIn(kSmslPlugged, "SMSL"), std::nullopt);
}

TEST_F(OutputDeviceWatchTest, APluggedCardIsPresentByName) {
  writeCards(kSmslPlugged);
  const auto device = stated(*watch());

  ASSERT_TRUE(device.has_value());
  EXPECT_EQ(device->card_id(), "AUDIO");
  EXPECT_EQ(device->name(), "SMSL USB AUDIO");
  EXPECT_TRUE(device->present());
}

TEST_F(OutputDeviceWatchTest, ACardThatGoesIsMissingUnderItsLastName) {
  writeCards(kSmslPlugged);
  const auto watched = watch();

  writeCards(kSmslGone);
  EXPECT_TRUE(watched->check());

  const auto device = stated(*watched);
  ASSERT_TRUE(device.has_value());
  EXPECT_EQ(device->name(), "SMSL USB AUDIO");
  EXPECT_FALSE(device->present());
}

TEST_F(OutputDeviceWatchTest, ACardThatComesBackIsPresentAgain) {
  writeCards(kSmslGone);
  const auto watched = watch();
  writeCards(kSmslPlugged);

  EXPECT_TRUE(watched->check());
  EXPECT_TRUE(stated(*watched)->present());
}

TEST_F(OutputDeviceWatchTest, NothingMovedIsNoChange) {
  writeCards(kSmslPlugged);
  const auto watched = watch();

  EXPECT_FALSE(watched->check());
}

TEST_F(OutputDeviceWatchTest, ACardNeverSeenIsMissingWithoutAName) {
  writeCards(kSmslGone);
  const auto device = stated(*watch());

  ASSERT_TRUE(device.has_value());
  EXPECT_EQ(device->card_id(), "AUDIO");
  EXPECT_EQ(device->name(), "");
  EXPECT_FALSE(device->present());
}

TEST_F(OutputDeviceWatchTest, AnOutputNamingNoCardStatesNothing) {
  writeCards(kSmslPlugged);
  device_ = "default";

  EXPECT_EQ(stated(*watch()), std::nullopt);
}

TEST_F(OutputDeviceWatchTest, NoListOfCardsStatesNothing) {
  EXPECT_EQ(stated(*watch()), std::nullopt);
}

TEST_F(OutputDeviceWatchTest, AnotherConfiguredDeviceIsWatchedOnTheNextCheck) {
  writeCards(kSmslPlugged);
  const auto watched = watch();
  writeCards(kSmslGone);
  device_ = "hdmi:CARD=vc4hdmi0,DEV=0";

  EXPECT_TRUE(watched->check());
  const auto device = stated(*watched);
  EXPECT_EQ(device->card_id(), "vc4hdmi0");
  EXPECT_EQ(device->name(), "vc4-hdmi-0");
  EXPECT_TRUE(device->present());
}

TEST_F(OutputDeviceWatchTest, TheTimerTellsOfAChange) {
  writeCards(kSmslPlugged);
  const auto watched = watch(1ms);
  int told = 0;
  watched->start([&] {
    ++told;
    watched->stop();
  });
  writeCards(kSmslGone);

  ioc_.run_for(5s);

  EXPECT_EQ(told, 1);
  EXPECT_FALSE(stated(*watched)->present());
}

TEST_F(OutputDeviceWatchTest, StoppedItLeavesTheLoopNoWork) {
  writeCards(kSmslPlugged);
  const auto watched = watch(1ms);
  watched->start([] {});
  watched->stop();

  ioc_.poll();

  EXPECT_TRUE(ioc_.stopped());
}

TEST_F(OutputDeviceWatchTest, StoppedItLetsGoOfWhatItWasToTell) {
  writeCards(kSmslPlugged);
  const auto watched = watch();
  auto told = std::make_shared<int>(0);
  const std::weak_ptr<int> held = told;
  watched->start([told] { ++*told; });
  told.reset();
  ASSERT_FALSE(held.expired());

  watched->stop();

  EXPECT_TRUE(held.expired());
}
