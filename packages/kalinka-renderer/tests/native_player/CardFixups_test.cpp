#include <gtest/gtest.h>

#include "CardFixups.h"

namespace {

AlsaOutput output(std::string pcm, std::string id, std::string driver,
                  std::string bus) {
  return {AlsaCard{std::move(id), "", {}, std::move(driver), 0, std::move(bus)},
          std::move(pcm)};
}

// As /proc/asound and sysfs name them on a Pi and a desktop.
const AlsaOutput kHifiberryDacPlus =
    output("HiFiBerry DAC+ HiFi pcm512x-hifi-0", "sndrpihifiberry",
           "RPi-simple", "platform");
const AlsaOutput kHifiberryDigi =
    output("HiFiBerry Digi+ Pro HiFi wm8804-spdif-0", "sndrpihifiberry",
           "RPi-WM8804", "platform");
const AlsaOutput kDacPro =
    output("RPi DAC Pro HiFi pcm512x-hifi-0", "DACPro", "RPi-simple", "platform");
const AlsaOutput kJustBoom =
    output("JustBoom DAC HiFi pcm512x-hifi-0", "sndrpijustboomd", "JustBoomDac",
           "platform");
const AlsaOutput kTopping = output("USB Audio", "D50s", "USB-Audio", "usb");
const AlsaOutput kOnboard = output("ALC3246 Analog", "PCH", "HDA-Intel", "pci");
const AlsaOutput kOnboardHdmi = output("HDMI 0", "PCH", "HDA-Intel", "pci");
const AlsaOutput kGraphicsHdmi = output("HDMI 2", "NVidia", "HDA-Intel", "pci");
const AlsaOutput kPiHdmi =
    output("MAI PCM i2s-hifi-0", "vc4hdmi0", "vc4-hdmi", "platform");
const AlsaOutput kOnboardSpdif =
    output("ALC1220 Digital", "PCH", "HDA-Intel", "pci");
// pipewire-alsa's PCM names the stream it plays into.
const AlsaOutput kPipeWire{std::nullopt, "alsa_playback.kalinka-renderer",
                           "pipewire"};

TEST(CardFixups, AHiFiBerryWaitsForItsClockWhicheverDriverItHas) {
  for (const AlsaOutput &hat : {kHifiberryDacPlus, kHifiberryDigi}) {
    const CardFixups fixups = cardFixups(hat);
    EXPECT_EQ(fixups.delayMs, 500u) << hat.card->driver;
    EXPECT_FALSE(fixups.reopen) << hat.card->driver;
    EXPECT_EQ(fixups.chosenFor, "HiFiBerry boards") << hat.card->driver;
  }
}

TEST(CardFixups, OtherPiAudioBoardsWaitToo) {
  for (const AlsaOutput &hat : {kDacPro, kJustBoom}) {
    const CardFixups fixups = cardFixups(hat);
    EXPECT_EQ(fixups.delayMs, 500u) << hat.card->id;
    EXPECT_EQ(fixups.chosenFor, "audio boards on a Raspberry Pi") << hat.card->id;
  }
}

TEST(CardFixups, UsbAudioAndHdAudioStartAtOnce) {
  EXPECT_EQ(cardFixups(kTopping), (CardFixups{0, false, "USB audio devices"}));
  EXPECT_EQ(cardFixups(kOnboard),
            (CardFixups{0, false, "built-in sound cards"}));
}

// A TV or receiver locks to each new format before it plays.
TEST(CardFixups, AnHdmiOutputKeepsTheWaitOnACardThatHasNone) {
  const CardFixups hdmi{500, false, "HDMI outputs"};
  EXPECT_EQ(cardFixups(kOnboardHdmi), hdmi);
  EXPECT_EQ(cardFixups(kGraphicsHdmi), hdmi);
  EXPECT_EQ(cardFixups(kPiHdmi), hdmi);
  EXPECT_EQ(cardFixups(output("HDMI1 (*)", "sofhdadsp", "sof-hda-dsp", "")),
            hdmi);
  EXPECT_EQ(cardFixups(output("HDMI 0", "Radeon", "Radeon", "pci")), hdmi);
}

// No sysfs, as in some containers: the driver still says what the card is.
TEST(CardFixups, TheTableNeedsNoBus) {
  EXPECT_EQ(cardFixups(output("USB Audio", "D50s", "USB-Audio", "")).delayMs,
            0u);
  EXPECT_EQ(cardFixups(output("ALC3246 Analog", "PCH", "HDA-Intel", ""))
                .delayMs,
            0u);
}

// A receiver on optical or coax locks to each new format as one on HDMI does.
TEST(CardFixups, AnSpdifOutputKeepsTheWaitWhateverCardItIsOn) {
  const CardFixups spdif{500, false, "S/PDIF outputs"};
  EXPECT_EQ(cardFixups(kOnboardSpdif), spdif);
  EXPECT_EQ(cardFixups(output("C-Media PCI IEC958", "CMI8738", "CMI8738-MC6",
                              "pci")),
            spdif);
  EXPECT_EQ(cardFixups(output("Allo DigiOne HiFi wm8804-spdif-0",
                              "sndallodigione", "AlloDigiOne", "platform")),
            spdif);
}

TEST(CardFixups, PipeWireIsReopenedForANewFormatAndKeepsTheWait) {
  EXPECT_EQ(cardFixups(kPipeWire), (CardFixups{500, true, "PipeWire"}));
}

// Its PCM's name is the stream's, the program's name in it.
TEST(CardFixups, PipeWireIsToldByItsSoundServerNotItsPcmName) {
  EXPECT_EQ(cardFixups(AlsaOutput{std::nullopt, "default", "pipewire"}),
            cardFixups(kPipeWire));
  EXPECT_EQ(cardFixups(AlsaOutput{std::nullopt,
                                  "ALSA <-> PipeWire PCM I/O Plugin"})
                .chosenFor,
            "outputs Kalinka does not recognise");
}

TEST(CardFixups, ACardTheTableLacksIsJudgedByItsBus) {
  EXPECT_EQ(cardFixups(output("USB Audio", "Fire", "6fire", "usb")),
            (CardFixups{0, false, "USB audio devices"}));
  EXPECT_EQ(cardFixups(output("Multichannel", "DG", "Xonar", "pci")),
            (CardFixups{0, false, "PCI sound cards"}));
}

TEST(CardFixups, AnythingElseKeepsTheWait) {
  const CardFixups unknown{500, false, "outputs Kalinka does not recognise"};
  EXPECT_EQ(cardFixups(output("Boss DAC HiFi", "BossDAC", "AlloBoss",
                              "platform")),
            unknown);
  EXPECT_EQ(cardFixups(output("bcm2835 Headphones", "Headphones",
                              "bcm2835_headpho", "platform")),
            unknown);
  EXPECT_EQ(cardFixups(AlsaOutput{std::nullopt,
                                  "alsa_playback.kalinka-renderer", "pulse"}),
            unknown);
  EXPECT_EQ(cardFixups(AlsaOutput{std::nullopt, "null"}), unknown);
}

// One busy elsewhere, say, so what it plays through could not be asked.
TEST(CardFixups, AnOutputThatDidNotOpenKeepsTheWaitAndSaysSo) {
  EXPECT_EQ(
      cardFixups(std::nullopt),
      (CardFixups{500, false, "outputs Kalinka could not open to identify"}));
}

// A board's own entry outranks a bus that would zero the wait.
TEST(CardFixups, TheTableComesBeforeTheBus) {
  EXPECT_EQ(cardFixups(output("HiFiBerry DAC+ HiFi pcm512x-hifi-0",
                              "sndrpihifiberry", "RPi-simple", "pci"))
                .delayMs,
            500u);
}

}  // namespace
