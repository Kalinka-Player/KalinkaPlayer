#include <gtest/gtest.h>

#include "AlsaVolumeControl.h"
#include "ScopedAlsaConfig.h"

TEST(AlsaVolumeControlTest, CubicScaleMatchesTheSoftwareGain) {
  const std::vector<double> db = cubicVolumeDb();
  ASSERT_EQ(db.size(), 101u);
  EXPECT_DOUBLE_EQ(db[0], -200.0);
  EXPECT_NEAR(db[50], -18.0618, 0.0001);
  EXPECT_NEAR(db[54] - db[28], 17.11, 0.01);
  EXPECT_DOUBLE_EQ(db[100], 0.0);
}

TEST(AlsaVolumeControlTest, OnlyTheSoundServerPluginsCountAsCubic) {
  EXPECT_TRUE(isSoundServerMixer(SND_CTL_TYPE_EXT, "pipewire"));
  EXPECT_TRUE(isSoundServerMixer(SND_CTL_TYPE_EXT, "pulse"));
  EXPECT_FALSE(isSoundServerMixer(SND_CTL_TYPE_HW, "pipewire"))
      << "a card that happens to be named so";
  EXPECT_FALSE(isSoundServerMixer(SND_CTL_TYPE_EXT, "bluealsa"));
  EXPECT_FALSE(isSoundServerMixer(SND_CTL_TYPE_HW, "sndrpihifiberry"));
}

TEST(AlsaVolumeControlTest, OnlyTheCardsOwnDevicesSkipSoftwareVolume) {
  EXPECT_TRUE(reachesTheCardItself("hw:CARD=vc4hdmi0,DEV=0"));
  EXPECT_TRUE(reachesTheCardItself("plughw:CARD=vc4hdmi0,DEV=0"));
  EXPECT_TRUE(reachesTheCardItself("hw:0,0"));
  EXPECT_FALSE(reachesTheCardItself("default:CARD=vc4hdmi0"))
      << "the Pi's HDMI default: plays through softvol";
  EXPECT_FALSE(reachesTheCardItself("default"));
  EXPECT_FALSE(reachesTheCardItself("pipewire"));
}

TEST(AlsaVolumeControlTest, SoftwareVolumeCountsOnlyWhereItIsHeard) {
  const std::vector<CardControl> softvol{
      {.name = "PCM Playback Volume", .software = true},
      {.name = "Master Volume", .software = true},
      {.name = "Digital Playback Volume"}};
  for (const auto *element : {"PCM", "Master"}) {
    EXPECT_FALSE(setsHeardVolume(element, 0, softvol, false)) << element;
    EXPECT_TRUE(setsHeardVolume(element, 0, softvol, true)) << element;
  }
  EXPECT_TRUE(setsHeardVolume("Digital", 0, softvol, false));
}

TEST(AlsaVolumeControlTest, AReadOnlyControlIsNoVolume) {
  const std::vector<CardControl> rmeAdi2{
      {.name = "AES Rate", .writable = false},
      {.name = "SPDIF Rate", .writable = false},
      {.name = "System Rate", .writable = false},
      {.name = "Current Frequency", .writable = false}};
  for (const auto &control : rmeAdi2) {
    EXPECT_FALSE(setsHeardVolume(control.name, 0, rmeAdi2, false))
        << control.name;
    EXPECT_FALSE(setsHeardVolume(control.name, 0, rmeAdi2, true))
        << control.name;
  }
  EXPECT_FALSE(setsHeardVolume(
      "PCM", 0, {{.name = "PCM Playback Volume", .writable = false}}, false));
}

TEST(AlsaVolumeControlTest, OneReadOnlyControlSpoilsTheWholeElement) {
  EXPECT_FALSE(setsHeardVolume("Digital", 0,
                               {{.name = "Digital", .writable = false},
                                {.name = "Digital Playback Volume"}},
                               false));
  EXPECT_FALSE(setsHeardVolume("Master", 0,
                               {{.name = "Master Volume", .writable = false},
                                {.name = "Master Playback Volume"}},
                               false));
}

TEST(AlsaVolumeControlTest, AVolumeIsJudgedByItsOwnControls) {
  const std::vector<CardControl> controls{
      {.name = "Digital", .software = true},
      {.name = "Digital Playback Volume"},
      {.name = "PCM Playback Volume", .writable = false},
      {.name = "PCM Playback Volume", .index = 1}};
  EXPECT_TRUE(setsHeardVolume("Digital", 0, controls, false));
  EXPECT_FALSE(setsHeardVolume("PCM", 0, controls, false));
  EXPECT_TRUE(setsHeardVolume("PCM", 1, controls, false));
  EXPECT_TRUE(setsHeardVolume("Depth", 0, controls, false))
      << "an element ALSA named some other way stays usable";
}

TEST(AlsaVolumeControlTest, AnAliasedControlDeviceIsStillLookedInto) {
  const ScopedAlsaConfig alsa{"ctl.server { type pipewire }\n"
                              "ctl.alias \"server\"\n"};
  if (!AlsaVolumeControl("server", "").available()) {
    GTEST_SKIP() << "no PipeWire mixer";
  }
  AlsaVolumeControl aliased("alias", "");
  ASSERT_TRUE(aliased.available());
  EXPECT_EQ(aliased.dbValues(), cubicVolumeDb());
}

TEST(AlsaVolumeControlTest, OnlyFixedOutputAtUnityLetsDsdOut) {
  EXPECT_TRUE(allowsDsd(VolumeMode::Fixed, std::nullopt)) << "no mixer";
  EXPECT_TRUE(allowsDsd(VolumeMode::Fixed, 100));
  EXPECT_FALSE(allowsDsd(VolumeMode::Fixed, 34))
      << "a mixer left below unity can scale DoP's markers away";
  EXPECT_FALSE(allowsDsd(VolumeMode::Fixed, -1)) << "a level it cannot read";
  for (auto mode :
       {VolumeMode::Software, VolumeMode::Hardware, VolumeMode::Auto}) {
    EXPECT_FALSE(allowsDsd(mode, 100));
  }
}
