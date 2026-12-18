#include <gtest/gtest.h>

#include <cstdlib>
#include <filesystem>

#include "AlsaDeviceEnumeration.h"
#include "ScopedAlsaConfig.h"

namespace {

const char *kHwDesc =
    "bcm2835 Headphones, bcm2835 Headphones\n"
    "Direct hardware device without any conversions";
const char *kHifiberryDesc =
    "snd_rpi_hifiberry_digi, HiFiBerry Digi+ Pro HiFi wm8804-spdif-0\n"
    "Hardware device with all software conversions";
const char *kHdmiDesc = "vc4-hdmi-1, MAI PCM i2s-hifi-0\nDefault Audio Device";

TEST(AlsaDeviceNaming, TheChipIdInFrontOfAConnectorGoesAway) {
  EXPECT_EQ(describeAlsaPcm("hw:CARD=Headphones,DEV=0", kHwDesc).label,
            "Headphones (direct)");
}

TEST(AlsaDeviceNaming, ADriverModuleIdYieldsToTheReadablePcmName) {
  const AlsaPcmDevice device =
      describeAlsaPcm("plughw:CARD=sndrpihifiberry,DEV=0", kHifiberryDesc);
  EXPECT_EQ(device.label, "HiFiBerry Digi+ Pro (converted)");
}

TEST(AlsaDeviceNaming, HdmiPortsAreCountedTheWayTheBoardIsLabelled) {
  EXPECT_EQ(describeAlsaPcm("default:CARD=vc4hdmi1", kHdmiDesc).label,
            "HDMI 2 (shared)");
}

TEST(AlsaDeviceNaming, HdmiFramingIsDirectAndStatusArgumentsAreNotDeviceNumbers) {
  EXPECT_EQ(describeAlsaPcm("hdmi:CARD=vc4hdmi1,DEV=0,AES3=0x01", kHdmiDesc).label,
            "HDMI 2 (direct)");
  EXPECT_EQ(describeAlsaPcm("hdmi:CARD=PCH,DEV=1,AES3=0x01", "HDA Intel PCH").label,
            "HDA Intel PCH #1 (direct)");
}

TEST(AlsaDeviceNaming, HdmiFramingSurvivesThePlaybackFilter) {
  EXPECT_TRUE(isPlaybackPcm(describeAlsaPcm("hdmi:CARD=vc4hdmi0,DEV=0,AES3=0x01", "")));
  EXPECT_FALSE(isPlaybackPcm(describeAlsaPcm("dmix:CARD=vc4hdmi0,DEV=0", "")));
  EXPECT_FALSE(isPlaybackPcm(describeAlsaPcm("sysdefault:CARD=vc4hdmi0", "")));
  auto capture = describeAlsaPcm("hw:CARD=USB,DEV=0", "");
  capture.ioid = "Input";
  EXPECT_FALSE(isPlaybackPcm(capture));
}

TEST(AlsaDeviceNaming, ASecondSubdeviceStaysDistinguishable) {
  EXPECT_EQ(describeAlsaPcm("hw:CARD=USB,DEV=1",
                            "Topping D10, USB Audio #1\nDirect hardware device "
                            "without any conversions")
                .label,
            "Topping D10 #1 (direct)");
}

TEST(AlsaDeviceNaming, TheAccessModeDecidesWhatTheDescriptionSays) {
  EXPECT_NE(describeAlsaPcm("hw:CARD=Headphones,DEV=0", kHwDesc)
                .description.find("without conversion"),
            std::string::npos);
  EXPECT_NE(describeAlsaPcm("plughw:CARD=sndrpihifiberry,DEV=0", kHifiberryDesc)
                .description.find("Convert audio only when"),
            std::string::npos);
}

TEST(AlsaDeviceNaming, TheDefaultAndTheNullSinkReadAsPlainEnglish) {
  EXPECT_EQ(describeAlsaPcm("default", "").label, "System default");
  EXPECT_EQ(describeAlsaPcm("null", "Discard all samples (playback)").label,
            "No output");
}

// "Default ALSA Output (currently PipeWire Media Server)" and friends.
TEST(AlsaDeviceNaming, AParentheticalAsideMovesToTheDescription) {
  const AlsaPcmDevice device = describeAlsaPcm(
      "default", "Default ALSA Output (currently PipeWire Media Server)");
  EXPECT_EQ(device.label, "System default");
  EXPECT_NE(device.description.find("Currently PipeWire Media Server."),
            std::string::npos);
}

TEST(AlsaDeviceNaming, AnAsideOnAnUnknownDeviceStillLeavesTheNameAlone) {
  const AlsaPcmDevice device =
      describeAlsaPcm("somedev", "Some Device (currently idle)\nA device");
  EXPECT_EQ(device.label, "Some Device");
  EXPECT_EQ(device.description, "A device. Currently idle.");
}

// No hint at all: a device configured before the card was unplugged.
TEST(AlsaDeviceNaming, ANameWithoutAHintStillGetsItsMode) {
  const AlsaPcmDevice device = describeAlsaPcm("hw:CARD=Gone,DEV=0", "");
  EXPECT_EQ(device.label, "hw:CARD=Gone,DEV=0 (direct)");
}

// What Fedora's ALSA hints with PipeWire installed: no hw: or plughw: at all.
std::vector<AlsaPcmDevice> hintsWithoutCards() {
  return {describeAlsaPcm("null", ""), describeAlsaPcm("pipewire", ""),
          describeAlsaPcm("default", ""),
          describeAlsaPcm("sysdefault:CARD=AUDIO",
                          "SMSL USB AUDIO, USB Audio\nDefault Audio Device")};
}

const AlsaCard kSmsl{"AUDIO", "SMSL USB AUDIO", {{0, "USB Audio", false}}};

class AlsaCardPcms : public ::testing::Test {
  ScopedAlsaConfig alsa_{kHdmiTestConfig};
};

std::vector<std::string> names(const std::vector<AlsaPcmDevice> &devices) {
  std::vector<std::string> out;
  for (const AlsaPcmDevice &device : devices) {
    out.push_back(device.name);
  }
  return out;
}

TEST_F(AlsaCardPcms, ACardAlsaDidNotHintIsStillOfferedDirectAndConverted) {
  const std::vector<AlsaPcmDevice> devices =
      withCardPcms(hintsWithoutCards(), {kSmsl});
  ASSERT_EQ(devices.size(), 6u);
  EXPECT_EQ(devices[4].name, "hw:CARD=AUDIO,DEV=0");
  EXPECT_EQ(devices[4].label, "SMSL USB AUDIO (direct)");
  EXPECT_EQ(devices[4].ioid, "Output");
  EXPECT_EQ(devices[5].name, "plughw:CARD=AUDIO,DEV=0");
  EXPECT_EQ(devices[5].label, "SMSL USB AUDIO (converted)");
}

TEST_F(AlsaCardPcms, AHintedPcmKeepsItsHintAndIsNotRepeated) {
  std::vector<AlsaPcmDevice> hinted = hintsWithoutCards();
  AlsaPcmDevice hint = describeAlsaPcm(
      "hw:CARD=AUDIO,DEV=0",
      "SMSL USB AUDIO, USB Audio\nDirect hardware device without any "
      "conversions");
  hint.ioid = "Output";
  hinted.push_back(hint);

  const std::vector<AlsaPcmDevice> devices = withCardPcms(hinted, {kSmsl});
  EXPECT_EQ(names(devices),
            (std::vector<std::string>{"null", "pipewire", "default",
                                      "sysdefault:CARD=AUDIO",
                                      "hw:CARD=AUDIO,DEV=0",
                                      "plughw:CARD=AUDIO,DEV=0"}));
}

TEST_F(AlsaCardPcms, EachCardListsItsDirectPcmsBeforeItsConvertedOnes) {
  const AlsaCard laptop{"sofhdadsp", "sof-hda-dsp",
                        {{0, "", true}, {3, "HDMI 1", false}}};
  const std::vector<AlsaPcmDevice> devices =
      withCardPcms({}, {laptop, kSmsl});
  EXPECT_EQ(names(devices),
            (std::vector<std::string>{
                "hw:CARD=sofhdadsp,DEV=0", "hw:CARD=sofhdadsp,DEV=3",
                "plughw:CARD=sofhdadsp,DEV=0", "plughw:CARD=sofhdadsp,DEV=3",
                "hw:CARD=AUDIO,DEV=0", "plughw:CARD=AUDIO,DEV=0"}));
}

TEST_F(AlsaCardPcms, APcmThatAlsoRecordsIsMarkedForBothDirections) {
  const AlsaCard card{"PCH", "HDA Intel PCH", {{0, "ALC3246 Analog", true}}};
  for (const AlsaPcmDevice &device : withCardPcms({}, {card})) {
    EXPECT_EQ(device.ioid, "") << device.name;
  }
}

const AlsaCard kPiHdmi{"vc4hdmi0", "vc4-hdmi-0", {{0, "MAI PCM", false}},
                        "vc4-hdmi", 2};

TEST_F(AlsaCardPcms, PiHdmiOffersOneFramedDirectOutputEvenWithoutHints) {
  const auto devices = withCardPcms({}, {kPiHdmi});
  ASSERT_EQ(devices.size(), 2u);
  EXPECT_EQ(devices[0].name, "hdmi:CARD=vc4hdmi0,DEV=0,AES3=0x01");
  EXPECT_EQ(devices[0].label, "HDMI 1 (direct)");
  EXPECT_EQ(devices[1].name, "plughw:CARD=vc4hdmi0,DEV=0");
}

TEST_F(AlsaCardPcms, HdmiAndRawHintsDoNotOfferThePiDirectOutputTwice) {
  const auto devices = withCardPcms(
      {describeAlsaPcm("hdmi:CARD=vc4hdmi0,DEV=0", "vc4-hdmi-0"),
       describeAlsaPcm("hw:CARD=vc4hdmi0,DEV=0", "vc4-hdmi-0")}, {kPiHdmi});
  EXPECT_EQ(names(devices), (std::vector<std::string>{
      "hdmi:CARD=vc4hdmi0,DEV=0,AES3=0x01", "plughw:CARD=vc4hdmi0,DEV=0"}));
}

TEST_F(AlsaCardPcms, ExistingPiRawSelectionsMigrateUsingTheDriverAndStableCardId) {
  for (const auto *name : {"hw:CARD=vc4hdmi0,DEV=0", "hw:vc4hdmi0,0", "hw:2,0",
                           "hw:CARD=2,DEV=0", "hw:2"})
    EXPECT_EQ(playbackDeviceName(name, {kPiHdmi}),
              "hdmi:CARD=vc4hdmi0,DEV=0,AES3=0x01") << name;
  for (const auto *name : {"hw:CARD=vc4hdmi0,DEV=1", "hw:2,1", "default:CARD=vc4hdmi0",
                           "plughw:CARD=vc4hdmi0,DEV=0", "default", "pipewire"})
    EXPECT_EQ(playbackDeviceName(name, {kPiHdmi}), name);
  EXPECT_EQ(playbackDeviceName("hw:CARD=vc4hdmi0,DEV=0", {}),
            "hw:CARD=vc4hdmi0,DEV=0");
  auto otherDriver = kPiHdmi;
  otherDriver.driver = "HDA-Intel";
  EXPECT_EQ(playbackDeviceName("hw:CARD=vc4hdmi0,DEV=0", {otherDriver}),
            "hw:CARD=vc4hdmi0,DEV=0");
}

// An asound.conf alias with no control of its own, as the default often is.
TEST(AlsaOutputBehind, AnAliasAnswersForThePcmItLeadsTo) {
  const ScopedAlsaConfig alsa{"pcm.sink { type null }\n"
                              "pcm.!default { type plug slave.pcm \"sink\" }\n"
                              "pcm.dac { type plug slave.pcm \"default\" }\n"};
  for (const char *name : {"default", "dac"}) {
    const std::optional<AlsaOutput> output = outputBehind(name);
    ASSERT_TRUE(output) << name;
    EXPECT_EQ(output->pcm, "sink") << name;
    EXPECT_FALSE(output->card) << name;
    EXPECT_EQ(output->soundServer, "") << name;
  }
}

// As pipewire-alsa sets up the default, whose PCM names only the stream.
TEST(AlsaOutputBehind, PipeWireIsToldByTheControlBesideItsPcm) {
  const ScopedAlsaConfig alsa{"pcm.!default { type pipewire }\n"
                              "ctl.!default { type pipewire }\n"};
  const std::optional<AlsaOutput> output = outputBehind("default");
  if (!output)
    GTEST_SKIP() << "No PipeWire, or no ALSA plugin for it";
  EXPECT_FALSE(output->card);
  EXPECT_EQ(output->soundServer, "pipewire");
}

TEST(AlsaOutputBehind, APcmThatDoesNotOpenTellsNothing) {
  const ScopedAlsaConfig alsa{"pcm.sink { type null }\n"};
  EXPECT_FALSE(outputBehind("missing"));
  EXPECT_FALSE(outputBehind("hw:CARD=Gone,DEV=0"));
}

// As sysfs files a USB DAC: the card's device, and the bus that device is on.
TEST(AlsaCardBus, TheBusIsTheSubsystemOfTheCardsDevice) {
  char pattern[] = "/tmp/kalinka-sysfs-XXXXXX";
  const std::filesystem::path sysfs = mkdtemp(pattern);
  std::filesystem::create_directories(sysfs / "bus" / "usb");
  std::filesystem::create_directories(sysfs / "card1" / "device");
  std::filesystem::create_directory_symlink(
      sysfs / "bus" / "usb", sysfs / "card1" / "device" / "subsystem");
  std::filesystem::create_directories(sysfs / "card2");

  EXPECT_EQ(soundCardBus(sysfs / "card1"), "usb");
  EXPECT_EQ(soundCardBus(sysfs / "card2"), "");
  std::filesystem::remove_all(sysfs);
}

}  // namespace
