#include <gtest/gtest.h>

#include "CardFixups.h"

namespace {

AlsaCard card(std::string id, std::string driver, std::string bus) {
  return {std::move(id), "", {}, std::move(driver), 0, std::move(bus)};
}

// As /proc/asound/cards and sysfs name them on a Pi and a desktop.
const AlsaCard kHifiberryDacPlus = card("sndrpihifiberry", "RPi-simple", "platform");
const AlsaCard kHifiberryDigi = card("sndrpihifiberry", "RPi-WM8804", "platform");
const AlsaCard kDacPro = card("DACPro", "RPi-simple", "platform");
const AlsaCard kJustBoom = card("sndrpijustboomd", "JustBoomDac", "platform");
const AlsaCard kTopping = card("D50s", "USB-Audio", "usb");
const AlsaCard kOnboard = card("PCH", "HDA-Intel", "pci");
const AlsaCard kPipeWire = card("pipewire", "PipeWire", "");

TEST(CardFixups, AHiFiBerryWaitsForItsClockWhicheverDriverItHas) {
  for (const AlsaCard &hat : {kHifiberryDacPlus, kHifiberryDigi}) {
    const CardFixups fixups = cardFixups(hat);
    EXPECT_EQ(fixups.delayMs, 500u) << hat.driver;
    EXPECT_FALSE(fixups.reopen) << hat.driver;
    EXPECT_EQ(fixups.chosenFor, "HiFiBerry boards") << hat.driver;
  }
}

TEST(CardFixups, OtherPiAudioBoardsWaitToo) {
  for (const AlsaCard &hat : {kDacPro, kJustBoom}) {
    const CardFixups fixups = cardFixups(hat);
    EXPECT_EQ(fixups.delayMs, 500u) << hat.id;
    EXPECT_EQ(fixups.chosenFor, "audio boards on a Raspberry Pi") << hat.id;
  }
}

TEST(CardFixups, UsbAudioAndHdAudioStartAtOnce) {
  EXPECT_EQ(cardFixups(kTopping), (CardFixups{0, false, "USB audio devices"}));
  EXPECT_EQ(cardFixups(kOnboard),
            (CardFixups{0, false, "built-in sound cards"}));
}

// No sysfs, as in some containers: the driver still says what the card is.
TEST(CardFixups, TheTableNeedsNoBus) {
  EXPECT_EQ(cardFixups(card("D50s", "USB-Audio", "")).delayMs, 0u);
  EXPECT_EQ(cardFixups(card("PCH", "HDA-Intel", "")).delayMs, 0u);
}

TEST(CardFixups, PipeWireIsReopenedForANewFormatAndKeepsTheWait) {
  EXPECT_EQ(cardFixups(kPipeWire), (CardFixups{500, true, "PipeWire"}));
}

TEST(CardFixups, ACardTheTableLacksIsJudgedByItsBus) {
  EXPECT_EQ(cardFixups(card("Fire", "6fire", "usb")),
            (CardFixups{0, false, "USB audio devices"}));
  EXPECT_EQ(cardFixups(card("DG", "Xonar", "pci")),
            (CardFixups{0, false, "PCI sound cards"}));
}

TEST(CardFixups, AnythingElseKeepsTheWait) {
  const CardFixups unknown{500, false, "outputs Kalinka does not recognise"};
  EXPECT_EQ(cardFixups(card("BossDAC", "AlloBoss", "platform")), unknown);
  EXPECT_EQ(cardFixups(card("Headphones", "bcm2835_headpho", "platform")),
            unknown);
  EXPECT_EQ(cardFixups(card("pulse", "PulseAudio", "")), unknown);
  EXPECT_EQ(cardFixups(std::nullopt), unknown);
}

// A board's own entry outranks a bus that would zero the wait.
TEST(CardFixups, TheTableComesBeforeTheBus) {
  EXPECT_EQ(cardFixups(card("sndrpihifiberry", "RPi-simple", "pci")).delayMs,
            500u);
}

}  // namespace
