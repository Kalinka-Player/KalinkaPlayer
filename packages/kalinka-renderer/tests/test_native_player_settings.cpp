#include "dsp/fir/FirImpulse.h"
#include <gmock/gmock.h>
#include <gtest/gtest.h>
#include <stdlib.h>

#include <alsa/asoundlib.h>
#include <boost/asio.hpp>
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <memory>
#include <optional>
#include <random>
#include <set>
#include <string>
#include <vector>

#include "AacTestData.h"
#include "DsdFormat.h"
#include "DashTestData.h"
#include "LocalHttpServer.h"
#include "ScopedAlsaConfig.h"
#include "SigmaDelta.h"
#include "Signals.h"
#include "TestHelpers.h"
#include "WavTestData.h"
#include "config/ConfigService.h"
#include "config/DspSettings.h"
#include "config/ProfileDownloads.h"
#include "config/SettingsPersistence.h"
#include "dsp/dsd/DsdFilterSetting.h"
#include "dsp/dsd/DsdGainSetting.h"
#include "dsp/dsd/DsdPcmRate.h"
#include "player/NativePlayer.h"

namespace fs = std::filesystem;
namespace renderer_pb = kalinka::renderer::v1;

namespace {

// The settings the graph is built with, as the config plane sees them. A temp
// prefix keeps the overrides file off the real machine, and the null device
// keeps the graph off its sound card.
class NativePlayerSettingsTest : public ::testing::Test {
protected:
  void SetUp() override {
    prefix_ = fs::temp_directory_path() /
              ("kalinka-player-settings-" + std::to_string(::getpid()));
    fs::create_directories(prefix_);
    setenv("KALINKA_PREFIX", prefix_.c_str(), 1);
    saveSettingsOverrides({{"output.device", "null"}});
    player_ = std::make_shared<NativePlayer>(ioc_);
  }

  void TearDown() override {
    player_.reset();
    unsetenv("KALINKA_PREFIX");
    std::error_code ec;
    fs::remove_all(prefix_, ec);
  }

  static const renderer_pb::ConfigField *
  field(const renderer_pb::ConfigSection &section, const std::string &path) {
    for (const renderer_pb::ConfigField &candidate : section.fields()) {
      if (candidate.path() == path) {
        return &candidate;
      }
    }
    return nullptr;
  }

  renderer_pb::ConfigSection output() const {
    renderer_pb::ConfigSection section;
    player_->fillConfig(section);
    return section;
  }

  renderer_pb::ConfigSection roomCorrection() const {
    renderer_pb::ConfigSection section;
    player_->dspSettings()->fillConfig(section);
    return section;
  }

  renderer_pb::ConfigSection buffers() const {
    renderer_pb::ConfigSection section;
    player_->bufferSettings()->fillConfig(section);
    return section;
  }

  renderer_pb::ConfigSection dsd() const {
    renderer_pb::ConfigSection section;
    player_->dsdSettings()->fillConfig(section);
    return section;
  }

  renderer_pb::ConfigSection network() const {
    renderer_pb::ConfigSection section;
    player_->networkSettings()->fillConfig(section);
    return section;
  }

  std::string error_;
  fs::path prefix_;
  boost::asio::io_context ioc_;
  std::shared_ptr<NativePlayer> player_;
};

class HdmiSettingsTest : public NativePlayerSettingsTest {
  ScopedAlsaConfig alsa_{kHdmiTestConfig};
};

class CustomHdmiSettingsTest : public NativePlayerSettingsTest {
  ScopedAlsaConfig alsa_{R"(
    pcm.null { type null }
    pcm.hdmi {
      @args [CARD DEV]
      @args.CARD { type string }
      @args.DEV { type integer }
      type null
    }
  )"};
};

// TearDown() drops the player before the server goes, as its streams need.
class NativePlayerStreamTest : public NativePlayerSettingsTest {
protected:
  renderer_pb::Source sourceAt(const std::string &path) const {
    renderer_pb::Source source;
    source.set_source_token(path);
    source.set_uri(server_.url(path));
    source.set_mime_type("audio/flac");
    return source;
  }

  // Delivers what the pumps post until done() holds or 20 s have passed.
  template <typename Done> bool runUntil(Done done) {
    // The last run's guard stopped the context as it let go.
    ioc_.restart();
    auto work = boost::asio::make_work_guard(ioc_);
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::seconds(20);
    while (!done() && std::chrono::steady_clock::now() < deadline) {
      ioc_.run_for(std::chrono::milliseconds(100));
    }
    return done();
  }

  /// Every state the player reports for `source` until it finishes or fails.
  std::vector<renderer_pb::PlaybackStateChanged>
  playToTheEnd(const renderer_pb::Source &source) {
    std::vector<renderer_pb::PlaybackStateChanged> states;
    player_->setStateSink([&](renderer_pb::Envelope &env) {
      if (env.has_playback_state_changed())
        states.push_back(env.playback_state_changed());
    });
    player_->setSource(source);
    EXPECT_TRUE(runUntil([&] {
      return std::ranges::any_of(states, [](const auto &state) {
        return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED ||
               state.state() == renderer_pb::PLAYBACK_STATE_ERROR;
      });
    }));
    player_->setStateSink({});
    player_->stop();
    ioc_.poll();
    return states;
  }

  // Delivers what the pumps post for a while longer, so a late report shows.
  void settle() {
    ioc_.restart();
    auto work = boost::asio::make_work_guard(ioc_);
    ioc_.run_for(std::chrono::milliseconds(300));
  }

  // Records every playback state from here on.
  void recordStates() {
    player_->setStateSink([this](renderer_pb::Envelope &env) {
      if (env.has_playback_state_changed()) {
        states_.push_back(env.playback_state_changed());
      }
    });
  }

  std::vector<renderer_pb::PlaybackStateChanged> stops() const {
    std::vector<renderer_pb::PlaybackStateChanged> stopped;
    std::ranges::copy_if(states_, std::back_inserter(stopped),
                         [](const renderer_pb::PlaybackStateChanged &state) {
                           return state.state() ==
                                  renderer_pb::PLAYBACK_STATE_STOPPED;
                         });
    return stopped;
  }

  bool anyInterrupted() const {
    return std::ranges::any_of(states_, [](const auto &state) {
      return state.interrupted();
    });
  }

  // Held after its first bytes, so the track is still on when a setting lands.
  bool playHeld() {
    recordStates();
    player_->setSource(sourceAt("/held"));
    const bool playing = runUntil([this] {
      return std::ranges::any_of(states_, [](const auto &state) {
        return state.state() == renderer_pb::PLAYBACK_STATE_PLAYING;
      });
    });
    states_.clear();
    return playing;
  }

  std::vector<renderer_pb::PlaybackStateChanged> states_;
  LocalHttpServer server_{testFile("tone880.flac")};
};

// A tenth of a second of DSD64 silence, served as the Core serves a DSF.
class NativePlayerDsdTest : public NativePlayerStreamTest {
protected:
  static std::string silence() {
    const uint8_t idle[] = {0, 1, 1, 0, 1, 0, 0, 1};
    std::vector<uint8_t> bits;
    while (bits.size() < 2822400 / 10)
      bits.insert(bits.end(), std::begin(idle), std::end(idle));
    const auto file = harness::dsfFile({bits, bits}, 2822400);
    return {file.begin(), file.end()};
  }

  /// A second of a 1 kHz tone at DSD's specified peak, 71 % modulation,
  /// which +6 dB takes past full scale.
  static std::string loud() {
    harness::SigmaDelta modulator(7, 64, 1.25);
    const auto bits = modulator.modulate(
        harness::sine(1000, 2822400, 2822400, 0.5 * std::pow(10.0, 3.1 / 20)));
    const auto file = harness::dsfFile({bits, bits}, 2822400);
    return {file.begin(), file.end()};
  }

  struct Reported {
    renderer_pb::PlaybackEvent event;
    /// The source last reported as heard when the event was.
    std::string heard;
  };

  /// The events reported while the DSFs at @p paths play to the end, one
  /// after the other, in `pcm` mode at @p level, on a device that plays in
  /// real time.
  std::vector<Reported> eventsPlaying(const std::vector<std::string> &paths,
                                      const std::string &level) {
    const ScopedAlsaConfig alsa{
        "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM
        "\" }\npcm.paced { type kalinka_paced }\n"};
    player_.reset();
    saveSettingsOverrides({{"output.device", "paced"},
                           {"output.dsd_mode", "pcm"},
                           {"output.dsd_gain_db", level}});
    player_ = std::make_shared<NativePlayer>(ioc_);
    std::vector<Reported> events;
    std::string heard;
    bool finished = false;
    player_->setStateSink([&](renderer_pb::Envelope &env) {
      if (env.has_source_changed())
        heard = env.source_changed().source_token();
      if (env.has_playback_event())
        events.push_back({env.playback_event(), heard});
      finished = finished || (env.has_playback_state_changed() &&
                              env.playback_state_changed().state() ==
                                  renderer_pb::PLAYBACK_STATE_FINISHED);
    });
    player_->setSource(dsf(paths.front()));
    for (size_t i = 1; i < paths.size(); ++i)
      player_->enqueueSource(dsf(paths[i]));
    EXPECT_TRUE(runUntil([&finished] { return finished; }));
    player_->setStateSink({});
    player_.reset();
    return events;
  }

  /// @p seconds of random DSD64, which every filter treats apart.
  static std::string noise(double seconds = 0.2) {
    std::mt19937 random(1);
    std::vector<uint8_t> bits(size_t(2822400 * seconds));
    for (auto &bit : bits)
      bit = random() & 1;
    const auto file = harness::dsfFile({bits, bits}, 2822400);
    return {file.begin(), file.end()};
  }

  renderer_pb::Source dsf(const std::string &path = "/silence.dsf") const {
    renderer_pb::Source source;
    source.set_source_token(path);
    source.set_uri(dsdServer_.url(path));
    source.set_mime_type("audio/dsf");
    return source;
  }

  /// The rate the device was opened at while the DSF played as PCM.
  std::optional<uint32_t> playedAt() {
    std::optional<uint32_t> rate;
    for (const auto &state : playToTheEnd(dsf())) {
      EXPECT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
          << state.error().message();
      if (state.has_device_info())
        rate = state.device_info().format().sample_rate_hz();
    }
    return rate;
  }

  /// The kinds and summaries of @p state's signal path.
  static std::vector<std::string>
  stepsOf(const renderer_pb::PlaybackStateChanged &state) {
    std::vector<std::string> steps;
    for (const auto &step : state.signal_path().steps())
      steps.push_back(step.kind() + ": " + step.summary());
    return steps;
  }

  LocalHttpServer dsdServer_{std::map<std::string, std::string, std::less<>>{
      {"/silence.dsf", silence()},
      {"/noise.dsf", noise()},
      {"/long.dsf", noise(1.5)},
      {"/loud.dsf", loud()}}};
};

TEST_F(NativePlayerSettingsTest, DsdSettingsExposeCapabilitiesAndPersistMode) {
  const auto section = output();
  EXPECT_EQ(field(section, "output.capabilities"), nullptr);
  const auto *bitDepth = field(section, "output.bit_depth");
  ASSERT_NE(bitDepth, nullptr);
  EXPECT_TRUE(bitDepth->read_only());
  EXPECT_THAT(bitDepth->value(), ::testing::MatchesRegex("Up to [0-9]+ bit"));
  const auto *sampleRate = field(section, "output.sample_rate");
  ASSERT_NE(sampleRate, nullptr);
  EXPECT_TRUE(sampleRate->read_only());
  EXPECT_THAT(sampleRate->value(),
              ::testing::MatchesRegex("Up to [0-9]+(\\.[0-9]+)? kHz"));
  EXPECT_EQ(field(section, "output.dsd_mode"), nullptr) << "in the DSD section";
  const auto dsdSection = dsd();
  const auto *mode = field(dsdSection, "output.dsd_mode");
  ASSERT_NE(mode, nullptr);
  EXPECT_EQ(mode->value(), "auto");
  EXPECT_EQ(mode->default_value(), "auto");
  EXPECT_EQ(mode->options_size(), 5);
  EXPECT_EQ(mode->apply(), renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK);
  ASSERT_TRUE(player_->dsdSettings()->applyConfig("output.dsd_mode", "dop",
                                                  error_));
  EXPECT_EQ(loadSettingsOverrides().at("output.dsd_mode"), "dop");
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(dsd(), "output.dsd_mode")->value(), "dop");
  EXPECT_FALSE(player_->applyConfig("output.dsd_mode", "bogus", error_));
  ASSERT_TRUE(player_->applyConfig("output.device", "default", error_));
  EXPECT_EQ(field(dsd(), "output.dsd_mode")->value(), "auto");
  EXPECT_FALSE(loadSettingsOverrides().contains("output.dsd_mode"));
}

TEST_F(NativePlayerSettingsTest, ANewDeviceSendsNativeDsdAndDopBackToAutomatic) {
  const auto modeAfterADeviceChange = [this](const std::string &mode) {
    EXPECT_TRUE(player_->applyConfig("output.device", "null", error_));
    EXPECT_TRUE(player_->applyConfig("output.dsd_mode", mode, error_));
    EXPECT_TRUE(player_->applyConfig("output.device", "default", error_));
    return field(dsd(), "output.dsd_mode")->value();
  };
  EXPECT_EQ(modeAfterADeviceChange("native"), "auto");
  EXPECT_EQ(modeAfterADeviceChange("dop"), "auto");
  EXPECT_EQ(modeAfterADeviceChange("pcm"), "pcm");
  EXPECT_EQ(modeAfterADeviceChange("disabled"), "disabled");
}

TEST_F(HdmiSettingsTest, SavedHdmiSelectionGetsAutomaticRateStatusWithoutLosingDop) {
  player_.reset();
  saveSettingsOverrides({{"output.device", "hdmi:CARD=Missing,DEV=0"},
                         {"output.volume_mode", "fixed"},
                         {"output.dsd_mode", "dop"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(output(), "output.device")->value(),
            "hdmi:CARD=Missing,DEV=0,AES3=0x01");
  EXPECT_EQ(loadSettingsOverrides().at("output.device"),
            "hdmi:CARD=Missing,DEV=0,AES3=0x01");
  EXPECT_EQ(field(dsd(), "output.dsd_mode")->value(), "dop");
}

TEST_F(CustomHdmiSettingsTest, SavedSelectionWithoutAes3StaysPlayableAfterStartup) {
  const std::string name = "hdmi:CARD=Custom,DEV=0";
  player_.reset();
  saveSettingsOverrides({{"output.device", name},
                         {"output.volume_mode", "fixed"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(output(), "output.device")->value(), name);
  EXPECT_EQ(loadSettingsOverrides().at("output.device"), name);
  EXPECT_EQ(field(output(), "output.bit_depth")->value(), "Up to 32 bit");
}

TEST_F(NativePlayerSettingsTest, OnlyASoundServersAcceptedRatesAreStated) {
  const auto playThrough = [&](const std::string &server) {
    player_.reset();
    player_ = std::make_shared<NativePlayer>(ioc_, [=](const std::string &) {
      return AlsaOutput{std::nullopt, "stream", server};
    });
    renderer_pb::Capabilities capabilities;
    player_->fillCapabilities(capabilities);
    return capabilities;
  };
  const auto server = playThrough("pipewire");
  EXPECT_TRUE(server.output_rates_hz().empty());
  EXPECT_FALSE(server.accepted_rates_hz().empty());
  EXPECT_EQ(field(output(), "output.sample_rate")->value(), "Set by the system");
  EXPECT_EQ(field(output(), "output.bit_depth"), nullptr);

  EXPECT_FALSE(playThrough("").output_rates_hz().empty());
}

TEST_F(NativePlayerSettingsTest, CardMixerIsRefusedForACardWithoutOne) {
  EXPECT_FALSE(player_->applyConfig("output.volume_mode", "hardware", error_));
  EXPECT_THAT(error_, ::testing::HasSubstr("no volume control"));
  EXPECT_EQ(field(output(), "output.volume_mode")->value(), "auto");
  EXPECT_FALSE(loadSettingsOverrides().contains("output.volume_mode"));
}

TEST_F(HdmiSettingsTest, ACardWithoutAMixerTakesCardMixerBackToAutomatic) {
  player_.reset();
  saveSettingsOverrides(
      {{"output.device", "null"}, {"output.volume_mode", "hardware"}});
  player_ = std::make_shared<NativePlayer>(ioc_);

  ASSERT_TRUE(player_->applyConfig("output.device", "hdmi:CARD=Missing,DEV=0",
                                   error_))
      << error_;

  EXPECT_EQ(field(output(), "output.volume_mode")->value(), "auto");
  EXPECT_FALSE(loadSettingsOverrides().contains("output.volume_mode"));
}

TEST_F(NativePlayerSettingsTest, DetailedHelpTravelsSeparatelyFromDescriptions) {
  ConfigService service(
      {player_, player_->dsdSettings(), player_->bufferSettings()});
  renderer_pb::ConfigSnapshot snapshot;
  service.fillSnapshot(snapshot);
  renderer_pb::ConfigSnapshot received;
  ASSERT_TRUE(received.ParseFromString(snapshot.SerializeAsString()));

  const auto &out = received.sections(0);
  EXPECT_TRUE(out.description().empty());
  for (const auto *path : {"output.device", "output.volume_mode",
                           "output.session_start_volume_ceiling_percent",
                           "output.format_change_delay_ms",
                           "output.reopen_on_format_change"}) {
    const auto *setting = field(out, path);
    ASSERT_NE(setting, nullptr) << path;
    EXPECT_FALSE(setting->help_details().empty()) << path;
    EXPECT_NE(setting->help_details(), setting->description()) << path;
  }
  for (const auto &setting : received.sections(1).fields()) {
    EXPECT_FALSE(setting.help_details().empty()) << setting.path();
    EXPECT_NE(setting.help_details(), setting.description()) << setting.path();
  }
  EXPECT_TRUE(field(out, "output.volume_mode")->description().empty());
  EXPECT_TRUE(field(out, "output.driver")->help_details().empty());
  EXPECT_FALSE(field(received.sections(2), "buffers.network_stream")
                   ->help_details().empty());
}

TEST_F(NativePlayerSettingsTest, ModeChoicesAreDescribedInTheirOwnOrder) {
  auto described = [this](const std::string &path) {
    const auto section = path == "output.volume_mode" ? output() : dsd();
    std::vector<std::string> values;
    for (const renderer_pb::ConfigOption &option :
         field(section, path)->options()) {
      EXPECT_FALSE(option.description().empty()) << path << " " << option.value();
      values.push_back(option.value());
    }
    return values;
  };
  EXPECT_THAT(described("output.volume_mode"),
              ::testing::ElementsAre("auto", "hardware", "software", "fixed"));
  EXPECT_THAT(described("output.dsd_mode"),
              ::testing::ElementsAre("disabled", "auto", "native", "dop",
                                     "pcm"));
}

TEST_F(NativePlayerSettingsTest, DsdIsTakenWhileTheDsdModeIsNotDisabled) {
  auto dsd = [this] {
    renderer_pb::Capabilities capabilities;
    player_->fillCapabilities(capabilities);
    return capabilities.dsd();
  };
  EXPECT_TRUE(dsd());
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "disabled", error_));
  EXPECT_FALSE(dsd());
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "native", error_));
  EXPECT_TRUE(dsd());
  // Automatic converts what the new card does not take as DSD.
  ASSERT_TRUE(player_->applyConfig("output.device", "default", error_));
  EXPECT_TRUE(dsd());
}

TEST_F(NativePlayerSettingsTest,
       RewImpulseSelectionValidatesBeforeChangingPlayback) {
  const auto dir = prefix_ / "var/lib/kalinka-renderer/dsp/fir";
  fs::create_directories(dir);
  wav_test::write(dir / "Room.WAV",
                  wav_test::file(32, 48000, 1, 131072, false, 32, true));
  wav_test::write(dir / "Bad.wav", {0});
  constexpr auto key = "output.rew_fir_profile";
  EXPECT_EQ(field(output(), key), nullptr);
  const auto section = roomCorrection();
  EXPECT_EQ(section.path(), "dsp");
  EXPECT_EQ(section.title(), "Room correction");
  const auto *profile = field(section, key);
  ASSERT_NE(profile, nullptr);
  EXPECT_TRUE(profile->supports_fir_import());
  EXPECT_TRUE(profile->matches_fir_rates());
  EXPECT_FALSE(profile->has_fir_response());
  EXPECT_EQ(profile->importance(), renderer_pb::CONFIG_IMPORTANCE_SIMPLE);
  ASSERT_EQ(profile->options_size(), 3);
  EXPECT_EQ(profile->options(2).value(), "Room.WAV");
  ASSERT_TRUE(player_->dspSettings()->applyConfig(key, "Room.WAV", error_)) << error_;
  EXPECT_FALSE(player_->dspSettings()->applyConfig(key, "Bad.wav", error_));
  EXPECT_FALSE(player_->dspSettings()->applyConfig(key, "../Room.WAV", error_));
  EXPECT_EQ(loadSettingsOverrides().at(key), "Room.WAV");
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  const auto selected = roomCorrection();
  const auto *wav = field(selected, key);
  ASSERT_NE(wav, nullptr);
  EXPECT_EQ(wav->value(), "Room.WAV");
  ASSERT_TRUE(wav->has_fir_response());
  EXPECT_EQ(wav->fir_response().sample_rate(), 48000u);
  EXPECT_EQ(wav->fir_response().source_rate(), 48000u);
  EXPECT_EQ(wav->fir_response().left_db_size(), 257);
  EXPECT_EQ(wav->fir_response().right_db_size(), 0);
  ASSERT_TRUE(player_->dspSettings()->applyConfig(key, "off", error_)) << error_;
  EXPECT_FALSE(loadSettingsOverrides().contains(key));
  EXPECT_FALSE(field(roomCorrection(), key)->has_fir_response());
}

TEST_F(NativePlayerSettingsTest,
       RewImpulseKeepsStereoFloatGainAndChannelOrder) {
  const auto file = prefix_ / "Room.wav";
  wav_test::write(file, wav_test::file(32, 44100, 2, 4, true, 32, true));
  const auto impulse = FirImpulse::load(file);
  EXPECT_EQ(impulse.rate, 44100u);
  EXPECT_THAT(impulse.channels[0],
              ::testing::ElementsAre(0., .125, 1., 0x1p-60));
  EXPECT_THAT(impulse.channels[1], ::testing::ElementsAre(0., -.5, -1., .5));
}

TEST_F(NativePlayerSettingsTest, HighRateFirImportsUseTheRendererBoardLimit) {
  const auto compatible = prefix_ / "compatible";
  EXPECT_EQ(FirImpulse::deviceTapLimit(compatible), 262144u);
  std::ofstream(compatible)
      << "raspberrypi,4-model-b" << '\0' << "brcm,bcm2711" << '\0';
  const auto pi4 = FirImpulse::deviceTapLimit(compatible);
  std::ofstream(compatible)
      << "raspberrypi,5-model-b" << '\0' << "brcm,bcm2712" << '\0';
  const auto pi5 = FirImpulse::deviceTapLimit(compatible);
  EXPECT_EQ(pi4, 262144u);
  EXPECT_EQ(pi5, 524288u);

  const auto wav = wav_test::file(16, 384000, 2, 524288);
  const std::string_view bytes(reinterpret_cast<const char *>(wav.data()),
                               wav.size());
  EXPECT_THROW(FirImpulse::decode(bytes, pi4), std::runtime_error);
  const auto impulse = FirImpulse::decode(bytes, pi5);
  EXPECT_EQ(impulse.rate, 384000u);
  EXPECT_EQ(impulse.channels[0].size(), 524288u);
  EXPECT_EQ(impulse.channels[1].size(), 524288u);

  const auto file = prefix_ / "Room.wav";
  wav_test::write(file, wav_test::file(16, 384000, 1, 262144));
  EXPECT_EQ(FirImpulse::load(file, pi4).channels[0].size(), 262144u);
  wav_test::write(file, wav_test::file(16, 192000, 1, 262145));
  EXPECT_THROW(FirImpulse::load(file, pi5), std::runtime_error);
}

TEST_F(NativePlayerDsdTest, PcmFirProfilePreservesDsdConversion) {
  const auto dir = prefix_ / "var/lib/kalinka-renderer/dsp/fir";
  fs::create_directories(dir);
  wav_test::write(dir / "Room.wav", wav_test::file(24, 48000, 2, 8));
  ASSERT_TRUE(
      player_->applyConfig("output.rew_fir_profile", "Room.wav", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "pcm", error_)) << error_;
  EXPECT_EQ(playedAt(), 176400u);
}

TEST_F(NativePlayerSettingsTest, SubwooferSettingsValidateAndSurviveRestart) {
  ASSERT_NE(field(output(), "output.channel_counts"), nullptr);
  EXPECT_EQ(field(output(), "output.channel_counts")->value(),
            "1, 2, 3, 4, 5, 6, 7, 8");
  EXPECT_EQ(field(output(), kSubwooferEnabled)->value(), "false");
  EXPECT_EQ(field(output(), kSubwooferMap)->apply(),
            renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK);
  ASSERT_TRUE(player_->applyConfig(kSubwooferMap, "R L", error_)) << error_;
  for (const auto *map : {"", "L -", "L R L", "L R SUB SUB", "L,R,SUB",
                          "L R SUB - - - - - -", "L R SUB\n"}) {
    EXPECT_FALSE(player_->applyConfig(kSubwooferMap, map, error_)) << map;
  }
  for (const auto *hz : {"0", "251", "oops"})
    EXPECT_FALSE(player_->applyConfig(kSubwooferCutoff, hz, error_));
  ASSERT_TRUE(player_->applyConfig(kSubwooferMap, "- SUB R L", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig(kSubwooferCutoff, "120", error_)) << error_;
  ASSERT_TRUE(player_->applyConfig(kSubwooferEnabled, "true", error_))
      << error_;
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(output(), kSubwooferEnabled)->value(), "true");
  EXPECT_EQ(field(output(), kSubwooferCutoff)->value(), "120");
  EXPECT_EQ(field(output(), kSubwooferMap)->value(), "- SUB R L");
  EXPECT_EQ(field(output(), kSubwooferMap)->apply(),
            renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK);
  EXPECT_FALSE(player_->applyConfig("output.direct_mode", "true", error_));
  EXPECT_FALSE(player_->applyConfig("output.dsd_mode", "native", error_));
  EXPECT_FALSE(player_->applyConfig("output.dsd_mode", "dop", error_));
  ASSERT_TRUE(player_->applyConfig(kSubwooferEnabled, "false", error_));
  ASSERT_TRUE(player_->applyConfig("output.direct_mode", "true", error_));
  EXPECT_FALSE(player_->applyConfig(kSubwooferEnabled, "true", error_));
}

TEST_F(NativePlayerSettingsTest, BassManagementFollowsTheSelectedOutput) {
  const ScopedAlsaConfig alsa{
      "pcm.null { type null }\n"
      "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM "\" }\n"
      "pcm.stereo { type kalinka_paced file \"" +
      (prefix_ / "stereo.raw").string() + "\" }"};
  ASSERT_TRUE(player_->applyConfig("output.device", "stereo", error_))
      << error_;
  auto section = output();
  ASSERT_NE(field(section, "output.channel_counts"), nullptr);
  EXPECT_EQ(field(section, "output.channel_counts")->value(), "1, 2");
  EXPECT_TRUE(field(section, kSubwooferEnabled)->read_only());
  EXPECT_FALSE(player_->applyConfig(kSubwooferEnabled, "true", error_));
  ASSERT_TRUE(player_->applyConfig("output.device", "null", error_)) << error_;
  EXPECT_FALSE(field(output(), kSubwooferEnabled)->read_only());
  ASSERT_TRUE(player_->applyConfig(kSubwooferEnabled, "true", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig(kSubwooferMap, "- SUB R L", error_));
  ASSERT_TRUE(player_->applyConfig("output.device", "stereo", error_));
  EXPECT_EQ(field(output(), kSubwooferEnabled)->value(), "false");
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(output(), kSubwooferEnabled)->value(), "false");
  EXPECT_TRUE(field(output(), kSubwooferEnabled)->read_only());
  EXPECT_EQ(field(output(), kSubwooferMap)->value(), "- SUB R L");
}

TEST_F(NativePlayerDsdTest, AutomaticDsdFeedsTheSubwooferAsPcm) {
  ASSERT_TRUE(player_->applyConfig(kSubwooferEnabled, "true", error_))
      << error_;
  bool opened = false;
  for (const auto &state : playToTheEnd(dsf())) {
    ASSERT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
        << state.error().message();
    if (state.has_device_info()) {
      opened = true;
      EXPECT_EQ(state.device_info().format().channels(), 3u);
      EXPECT_EQ(state.device_info().format().sample_rate_hz(), 176400u);
    }
  }
  EXPECT_TRUE(opened);
}

TEST_F(NativePlayerSettingsTest, ACardThatComesBackStatesWhatItPlays) {
  player_.reset();
  saveSettingsOverrides({{"output.device", "late"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  const auto stated = [this] {
    renderer_pb::Capabilities capabilities;
    player_->fillCapabilities(capabilities);
    return std::pair{capabilities.output_rates_hz_size(),
                     capabilities.accepted_rates_hz_size()};
  };
  EXPECT_EQ(stated(), std::pair(0, 0));

  const ScopedAlsaConfig alsa{"pcm.late { type null }\n"};
  const auto [played, accepted] = stated();
  EXPECT_GT(played, 0);
  EXPECT_GT(accepted, 0);
}

TEST_F(NativePlayerSettingsTest, EveryContainerWithADecoderIsListed) {
  renderer_pb::Capabilities capabilities;
  player_->fillCapabilities(capabilities);
  std::vector<std::string> listed;
  for (const renderer_pb::MediaFormat &format : capabilities.formats()) {
    std::string entry = format.media_type();
    EXPECT_EQ(format.frame_ranges(),
              entry == "audio/flac" || entry == "audio/wav");
    for (const std::string &codec : format.codecs()) {
      entry += " " + codec;
    }
    listed.push_back(entry);
  }
  EXPECT_THAT(listed, ::testing::ElementsAre(
                          "audio/flac", "audio/mpeg", "audio/wav",
                          "audio/ogg vorbis", "audio/mp4 aac flac alac",
                          "audio/aac", "audio/x-musepack",
                          "application/dash+xml aac flac", "audio/dsd"));
}

TEST_F(NativePlayerSettingsTest, AnOutputWithoutDsdSaysSoRatherThanNothing) {
  renderer_pb::Capabilities capabilities;
  player_->fillCapabilities(capabilities);
  EXPECT_TRUE(capabilities.has_dsd_output());
  EXPECT_TRUE(capabilities.dsd_output().rates_hz().empty());
}

TEST_F(NativePlayerSettingsTest, ASessionsVolumeIsToldOfAsItBeginsAndEnds) {
  int told = 0;
  player_->onSessionVolume([&told] { ++told; });
  ASSERT_TRUE(player_->beginSessionVolume({.forceFixedOutput = true}, error_))
      << error_;
  EXPECT_EQ(told, 1);
  player_->endSessionVolume();
  EXPECT_EQ(told, 2);
}

TEST_F(NativePlayerSettingsTest, DsdIsListedOnlyWhileItIsTaken) {
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "disabled", error_));
  renderer_pb::Capabilities capabilities;
  player_->fillCapabilities(capabilities);
  for (const renderer_pb::MediaFormat &format : capabilities.formats()) {
    EXPECT_NE(format.media_type(), "audio/dsd");
  }
  EXPECT_EQ(capabilities.formats_size(), 8);
}

TEST_F(NativePlayerSettingsTest, TheDspSaysWhatItIsBuiltToDo) {
  renderer_pb::Capabilities capabilities;
  player_->fillCapabilities(capabilities);
  ASSERT_TRUE(capabilities.has_dsp());
  EXPECT_TRUE(capabilities.dsp().dsd_to_pcm());
  EXPECT_THAT(capabilities.dsp().steps(),
              ::testing::ElementsAre("channels", "float", "dsd_to_pcm", "fir",
                                     "peq", "preamp", "dsd_gain", "volume",
                                     "dither", "integer", "zero_padding",
                                     "repack"));
  EXPECT_EQ(capabilities.dsp().max_output_channels(), 8u);
}

// A new card may hold the level differently, through a mixer or in software,
// and a Core only learns the volume when it is told.
TEST_F(NativePlayerSettingsTest, ANewDeviceRestatesTheVolume) {
  // Landing on the null device keeps the test off whatever card CI has.
  ASSERT_TRUE(player_->applyConfig("output.device", "default", error_))
      << error_;
  std::vector<renderer_pb::VolumeChanged> told;
  player_->setStateSink([&told](renderer_pb::Envelope &env) {
    if (env.has_volume_changed()) {
      told.push_back(env.volume_changed());
    }
  });

  ASSERT_TRUE(player_->applyConfig("output.device", "null", error_)) << error_;

  ASSERT_EQ(told.size(), 1u);
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(told.back().volume().backend(), snapshot.volume().backend());
  EXPECT_EQ(told.back().volume().current(), snapshot.volume().current());
  EXPECT_FALSE(told.back().external());
}

TEST_F(NativePlayerSettingsTest, InvalidPersistedDsdModeUsesTheDefault) {
  saveSettingsOverrides(
      {{"output.device", "null"}, {"output.dsd_mode", "bogus"}});
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(dsd(), "output.dsd_mode")->value(), "auto");
}

TEST_F(NativePlayerSettingsTest, TheSinkIsBufferedAsTheServerUsedToBufferIt) {
  const renderer_pb::ConfigSection section = output();

  const renderer_pb::ConfigField *latency = field(section, "output.latency_ms");
  ASSERT_NE(latency, nullptr);
  EXPECT_EQ(latency->value(), "160");
  EXPECT_EQ(latency->default_value(), "160");
  EXPECT_EQ(latency->type(), renderer_pb::CONFIG_FIELD_TYPE_INT);
  EXPECT_EQ(latency->apply(), renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK);

  const renderer_pb::ConfigField *period = field(section, "output.period_ms");
  ASSERT_NE(period, nullptr);
  EXPECT_EQ(period->value(), "40");
  EXPECT_EQ(period->default_value(), "40");
}

TEST_F(NativePlayerSettingsTest, TheCardIsGivenTimeToSyncAfterAFormatChange) {
  const renderer_pb::ConfigSection section = output();

  const renderer_pb::ConfigField *delay =
      field(section, "output.format_change_delay_ms");
  ASSERT_NE(delay, nullptr);
  EXPECT_EQ(delay->value(), "500");
  EXPECT_EQ(delay->default_value(), "500");
}

// Outputs a stand-in lookup tells, each a null sink to ALSA. One that is busy
// does not open for the lookup, as one in use elsewhere would not.
class CardDefaultsTest : public NativePlayerStreamTest {
protected:
  static constexpr const char *kDelay = "output.format_change_delay_ms";
  static constexpr const char *kReopen = "output.reopen_on_format_change";

  void SetUp() override {
    NativePlayerStreamTest::SetUp();
    saveSettingsOverrides({{"output.device", "hat"}});
    restart();
  }

  // A renderer started again over what is saved.
  void restart() {
    player_.reset();
    player_ = std::make_shared<NativePlayer>(
        ioc_, [this](const std::string &pcm) -> std::optional<AlsaOutput> {
          if (busy_.contains(pcm))
            return std::nullopt;
          const AlsaCard pch{"PCH", "HDA Intel PCH", {}, "HDA-Intel", 0, "pci"};
          if (pcm == "hat")
            return AlsaOutput{AlsaCard{"sndrpihifiberry",
                                       "snd_rpi_hifiberry_dacplus",
                                       {}, "RPi-simple", 2, "platform"},
                              "HiFiBerry DAC+ HiFi pcm512x-hifi-0"};
          if (pcm == "dac")
            return AlsaOutput{
                AlsaCard{"D50s", "Topping D50s", {}, "USB-Audio", 3, "usb"},
                "USB Audio"};
          if (pcm == "xonar")
            return AlsaOutput{AlsaCard{"DG", "Xonar DG", {}, "Xonar", 1, "pci"},
                              "Multichannel"};
          if (pcm == "speakers")
            return AlsaOutput{pch, "ALC3246 Analog"};
          if (pcm == "tv")
            return AlsaOutput{pch, "HDMI 0"};
          if (pcm == "null")
            return AlsaOutput{std::nullopt, "null"};
          return std::nullopt;
        });
  }

  void select(const std::string &device) {
    ASSERT_TRUE(player_->applyConfig("output.device", device, error_))
        << error_;
  }

  void set(const std::string &path, const std::string &value) {
    ASSERT_TRUE(player_->applyConfig(path, value, error_)) << error_;
  }

  const renderer_pb::ConfigField &knob(const std::string &path) {
    page_ = output();
    return *field(page_, path);
  }

  std::optional<std::string> saved(const std::string &path) const {
    const auto overrides = loadSettingsOverrides();
    const auto found = overrides.find(path);
    return found == overrides.end() ? std::nullopt
                                    : std::optional(found->second);
  }

  /// From a track handed over to the renderer to it playing.
  std::chrono::milliseconds startTime() {
    std::optional<std::chrono::steady_clock::time_point> playing;
    player_->setStateSink([&playing](renderer_pb::Envelope &env) {
      if (!playing && env.has_playback_state_changed() &&
          env.playback_state_changed().state() ==
              renderer_pb::PLAYBACK_STATE_PLAYING)
        playing = std::chrono::steady_clock::now();
    });
    const auto handed = std::chrono::steady_clock::now();
    player_->setSource(sourceAt("/held"));
    EXPECT_TRUE(runUntil([&playing] { return playing.has_value(); }));
    player_->setStateSink({});
    player_->stop();
    ioc_.poll();
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        playing.value_or(handed) - handed);
  }

  ScopedAlsaConfig alsa_{"pcm.null { type null }\npcm.hat { type null }\n"
                         "pcm.dac { type null }\npcm.xonar { type null }\n"
                         "pcm.speakers { type null }\npcm.tv { type null }\n"};
  renderer_pb::ConfigSection page_;
  std::set<std::string> busy_;
};

TEST_F(CardDefaultsTest, AUsbDacStartsAtOnceAndTheSettingsPageSaysWhy) {
  select("dac");

  EXPECT_EQ(knob(kDelay).value(), "0");
  EXPECT_EQ(knob(kDelay).default_value(), "0");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith(
                  "\n\nThis output’s default is 0 ms, as for USB audio "
                  "devices."));
  EXPECT_EQ(knob(kReopen).value(), "false");
  EXPECT_EQ(knob(kReopen).default_value(), "false");
  EXPECT_THAT(knob(kReopen).help_details(),
              ::testing::EndsWith("default is off, as for USB audio devices."));
  EXPECT_FALSE(saved(kDelay));
}

TEST_F(CardDefaultsTest, AHiFiBerryKeepsItsWait) {
  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith("default is 500 ms, as for HiFiBerry boards."));
}

TEST_F(CardDefaultsTest, AnHdmiPortKeepsTheWaitItsCardsSpeakersDoNotNeed) {
  select("speakers");
  EXPECT_EQ(knob(kDelay).value(), "0");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith("as for built-in sound cards."));

  select("tv");
  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith("default is 500 ms, as for HDMI outputs."));
}

TEST_F(CardDefaultsTest, ACardTheTableLacksIsJudgedByItsBus) {
  select("xonar");

  EXPECT_EQ(knob(kDelay).default_value(), "0");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith("as for PCI sound cards."));
}

TEST_F(CardDefaultsTest, AnOutputWithNoCardToTellKeepsTheWait) {
  select("null");

  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith("as for outputs Kalinka does not recognise."));
}

TEST_F(CardDefaultsTest, AnOutputThatDoesNotOpenKeepsTheWaitAndSaysWhy) {
  busy_.insert("dac");
  select("dac");

  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  EXPECT_THAT(knob(kDelay).help_details(),
              ::testing::EndsWith(
                  "as for outputs Kalinka could not open to identify."));
}

// 500 is only a stand-in for the busy DAC's default, which is 0 once it opens.
TEST_F(CardDefaultsTest, AValueSetWhileTheOutputDoesNotOpenIsKeptOnceItDoes) {
  busy_.insert("dac");
  select("dac");
  set(kDelay, "500");
  set(kReopen, "false");
  EXPECT_EQ(saved(kDelay), "500");
  EXPECT_EQ(saved(kReopen), "false");

  busy_.clear();
  restart();

  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "0");
  EXPECT_EQ(saved(kDelay), "500");
}

TEST_F(CardDefaultsTest, EachDeviceBringsItsOwnDefault) {
  select("dac");
  ASSERT_EQ(knob(kDelay).value(), "0");
  select("hat");
  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  EXPECT_FALSE(saved(kDelay));
}

// A busy runner can only slow a start down: the HiFiBerry's wait is a floor,
// and a DAC that paid it would pay it on every start, so its fastest of three
// is judged.
TEST_F(CardDefaultsTest, TheGraphWaitsAsTheCardNeeds) {
  EXPECT_GE(startTime(), std::chrono::milliseconds(500));

  select("dac");
  auto dac = startTime();
  for (int run = 1; run < 3; ++run)
    dac = std::min(dac, startTime());

  EXPECT_LT(dac, std::chrono::milliseconds(500));
}

TEST_F(CardDefaultsTest, AValueSetByHandWinsOnEveryCard) {
  select("dac");
  set(kDelay, "300");
  set(kReopen, "true");

  for (const char *device : {"dac", "hat", "null"}) {
    SCOPED_TRACE(device);
    select(device);
    EXPECT_EQ(knob(kDelay).value(), "300");
    EXPECT_EQ(knob(kReopen).value(), "true");
    EXPECT_EQ(saved(kDelay), "300");
    EXPECT_EQ(saved(kReopen), "true");
  }
  EXPECT_EQ(knob(kDelay).default_value(), "500");
  restart();
  EXPECT_EQ(knob(kDelay).value(), "300");
}

// Equal on this card, but not on the next: the value stays the one set.
TEST_F(CardDefaultsTest, AValueSetByHandIsKeptWhereTheCardAgrees) {
  select("dac");
  set(kDelay, "500");
  select("hat");
  set("output.latency_ms", "200");
  EXPECT_EQ(saved(kDelay), "500");

  restart();
  select("dac");

  EXPECT_EQ(knob(kDelay).value(), "500");
  EXPECT_EQ(knob(kDelay).default_value(), "0");
}

TEST_F(CardDefaultsTest, TheCardsOwnDefaultWrittenBackHandsTheValueToTheCard) {
  set(kDelay, "200");
  set(kDelay, "500");
  EXPECT_FALSE(saved(kDelay));
  select("dac");
  EXPECT_EQ(knob(kDelay).value(), "0");

  set(kDelay, "500");
  select("hat");
  ASSERT_EQ(saved(kDelay), "500");
  set(kDelay, "500");
  EXPECT_FALSE(saved(kDelay));
  select("dac");
  EXPECT_EQ(knob(kDelay).value(), "0");
}

TEST_F(NativePlayerSettingsTest, RepeatedSnapshotsAdvanceAndPauseFreezesPosition) {
  SKIP_UNLESS_PLAYED_IN_REAL_TIME();
  ASSERT_TRUE(player_->applyConfig("output.device", testDevice(), error_)) << error_;
  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "software", error_)) << error_;
  player_->setVolume(0);
  renderer_pb::Source source;
  source.set_source_token("snapshot-clock");
  source.set_uri("file://" + std::string(KALINKA_TEST_DATA_DIR) + "/ladder.ogg");
  source.set_mime_type("audio/ogg");
  player_->setSource(source);
  auto awaitState = [&](renderer_pb::PlaybackState wanted) {
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(3);
    renderer_pb::StateSnapshot state;
    do {
      ioc_.restart();
      ioc_.run_for(std::chrono::milliseconds(10));
      player_->fillSnapshot(state);
      if (state.playback_state() == wanted)
        return true;
    } while (std::chrono::steady_clock::now() < deadline);
    return false;
  };
  ASSERT_TRUE(awaitState(renderer_pb::PLAYBACK_STATE_PLAYING));
  renderer_pb::StateSnapshot previous;
  player_->fillSnapshot(previous);
  for (int i = 0; i < 3; ++i) {
    std::this_thread::sleep_for(std::chrono::milliseconds(150));
    renderer_pb::StateSnapshot next;
    player_->fillSnapshot(next);
    EXPECT_EQ(next.playback_state(), renderer_pb::PLAYBACK_STATE_PLAYING);
    EXPECT_GE(next.position_ms(), previous.position_ms() + 100);
    previous = next;
  }
  player_->pause();
  ASSERT_TRUE(awaitState(renderer_pb::PLAYBACK_STATE_PAUSED));
  player_->fillSnapshot(previous);
  std::this_thread::sleep_for(std::chrono::milliseconds(200));
  renderer_pb::StateSnapshot paused;
  player_->fillSnapshot(paused);
  EXPECT_EQ(paused.position_ms(), previous.position_ms());
  player_->stop();
}

TEST_F(NativePlayerSettingsTest, OnlyWhatAUserPicksIsOnThePageProper) {
  const renderer_pb::ConfigSection section = output();

  EXPECT_EQ(field(section, "output.device")->importance(),
            renderer_pb::CONFIG_IMPORTANCE_SIMPLE);
  EXPECT_EQ(field(section, "output.volume_mode")->importance(),
            renderer_pb::CONFIG_IMPORTANCE_SIMPLE);
  EXPECT_EQ(field(section, "output.session_start_volume_ceiling_percent")
                ->importance(),
            renderer_pb::CONFIG_IMPORTANCE_SIMPLE);
  EXPECT_EQ(field(section, "output.driver")->importance(),
            renderer_pb::CONFIG_IMPORTANCE_EXPERT);
  EXPECT_EQ(field(section, "output.latency_ms")->importance(),
            renderer_pb::CONFIG_IMPORTANCE_EXPERT);
  const renderer_pb::ConfigSection buffering = buffers();
  for (const renderer_pb::ConfigField &knob : buffering.fields()) {
    EXPECT_EQ(knob.importance(), renderer_pb::CONFIG_IMPORTANCE_EXPERT)
        << knob.path();
  }
}

TEST_F(NativePlayerSettingsTest, BufferingIsItsOwnSection) {
  const renderer_pb::ConfigSection section = buffers();

  EXPECT_EQ(section.path(), "buffers");
  EXPECT_EQ(section.fields_size(), 10);
  for (const renderer_pb::ConfigField &knob : section.fields()) {
    EXPECT_TRUE(knob.path().starts_with("buffers."));
    EXPECT_FALSE(knob.value().empty()) << knob.path();
    EXPECT_EQ(knob.value(), knob.default_value()) << knob.path();
  }
}

TEST_F(NativePlayerSettingsTest, AWrittenKnobIsKeptAndPersisted) {
  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "250", error_))
      << error_;

  EXPECT_EQ(field(output(), "output.latency_ms")->value(), "250");
  EXPECT_EQ(loadSettingsOverrides().at("output.latency_ms"), "250");
}

TEST_F(NativePlayerSettingsTest, WritingTheDefaultBackLeavesNothingStored) {
  ASSERT_TRUE(player_->applyConfig("output.period_ms", "80", error_)) << error_;
  ASSERT_TRUE(player_->applyConfig("output.period_ms", "40", error_)) << error_;

  EXPECT_FALSE(loadSettingsOverrides().contains("output.period_ms"));
  EXPECT_EQ(field(output(), "output.period_ms")->value(), "40");
}

TEST_F(NativePlayerSettingsTest, BufferWritesGoThroughTheBufferingSection) {
  auto section = player_->bufferSettings();

  ASSERT_TRUE(section->applyConfig("buffers.mpeg", "200000", error_)) << error_;

  EXPECT_EQ(field(buffers(), "buffers.mpeg")->value(), "200000");
  EXPECT_EQ(loadSettingsOverrides().at("buffers.mpeg"), "200000");
}

TEST_F(NativePlayerSettingsTest, TheStallTimeoutIsInTheNetworkSection) {
  const renderer_pb::ConfigSection section = network();

  EXPECT_EQ(section.path(), "network");
  ASSERT_EQ(section.fields_size(), 2);
  const renderer_pb::ConfigField &timeout = section.fields(0);
  EXPECT_EQ(timeout.path(), "network.stall_timeout_s");
  EXPECT_EQ(timeout.value(), "15");
  EXPECT_EQ(timeout.default_value(), "15");
  EXPECT_EQ(timeout.type(), renderer_pb::CONFIG_FIELD_TYPE_INT);
  EXPECT_EQ(timeout.unit(), "s");
  EXPECT_EQ(timeout.importance(), renderer_pb::CONFIG_IMPORTANCE_EXPERT);
  EXPECT_EQ(timeout.apply(), renderer_pb::APPLY_COST_INSTANT);
  ASSERT_TRUE(timeout.has_range());
  EXPECT_EQ(timeout.range().min(), 5);
  EXPECT_EQ(timeout.range().max(), 300);
}

TEST_F(NativePlayerSettingsTest, RedirectLimitDefaultsToThreeInTheNetworkSection) {
  const renderer_pb::ConfigSection section = network();
  const renderer_pb::ConfigField *limit =
      field(section, "network.max_redirects");
  ASSERT_NE(limit, nullptr);
  EXPECT_EQ(limit->value(), "3");
  EXPECT_EQ(limit->default_value(), "3");
  EXPECT_EQ(limit->type(), renderer_pb::CONFIG_FIELD_TYPE_INT);
  EXPECT_EQ(limit->importance(), renderer_pb::CONFIG_IMPORTANCE_EXPERT);
  EXPECT_EQ(limit->apply(), renderer_pb::APPLY_COST_INSTANT);
  ASSERT_TRUE(limit->has_range());
  EXPECT_EQ(limit->range().min(), 0);
  EXPECT_EQ(limit->range().max(), 10);
  EXPECT_EQ(limit->range().step(), 1);
}

TEST_F(NativePlayerSettingsTest, RedirectLimitIsPersistedAndCanResetToDefault) {
  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.max_redirects", "5", error_)) << error_;
  EXPECT_EQ(loadSettingsOverrides().at("network.max_redirects"), "5");

  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(network(), "network.max_redirects")->value(), "5");

  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.max_redirects", "3", error_)) << error_;
  EXPECT_EQ(field(network(), "network.max_redirects")->value(), "3");
  EXPECT_FALSE(loadSettingsOverrides().contains("network.max_redirects"));
}

TEST_F(NativePlayerSettingsTest, RedirectLimitWritesValidateTheDeclaredRange) {
  ConfigService service{{player_->networkSettings()}};
  renderer_pb::ConfigUpdate update;
  auto *setting = update.add_settings();
  setting->set_path("network.max_redirects");
  for (const char *value : {"-1", "11", "1.5", "many"}) {
    SCOPED_TRACE(value);
    setting->set_value(value);
    renderer_pb::ConfigResult result;
    service.apply(update, result);
    ASSERT_EQ(result.outcomes_size(), 1);
    EXPECT_FALSE(result.outcomes(0).applied());
    EXPECT_FALSE(result.outcomes(0).error().empty());
    EXPECT_EQ(field(network(), "network.max_redirects")->value(), "3");
    EXPECT_FALSE(loadSettingsOverrides().contains("network.max_redirects"));
  }
  for (const char *value : {"0", "10"}) {
    SCOPED_TRACE(value);
    setting->set_value(value);
    renderer_pb::ConfigResult result;
    service.apply(update, result);
    ASSERT_EQ(result.outcomes_size(), 1);
    EXPECT_TRUE(result.outcomes(0).applied());
    EXPECT_EQ(field(network(), "network.max_redirects")->value(), value);
    EXPECT_EQ(loadSettingsOverrides().at("network.max_redirects"), value);
  }
}

TEST_F(NativePlayerSettingsTest, TheDsdSectionHoldsTheModeThenTheRateThenTheFilter) {
  const renderer_pb::ConfigSection section = dsd();
  EXPECT_EQ(section.path(), "dsd");
  EXPECT_EQ(section.title(), "DSD");
  std::vector<std::string> paths;
  for (const renderer_pb::ConfigField &field : section.fields())
    paths.push_back(field.path());
  EXPECT_THAT(paths, ::testing::ElementsAre(
                         "output.dsd_mode", "output.dsd_pcm_rate",
                         "output.dsd_filter", "output.dsd_gain_db"))
      << "the names stored settings are kept under";
  for (const auto *path :
       {"output.dsd_pcm_rate", "output.dsd_filter", "output.dsd_gain_db"})
    EXPECT_EQ(field(output(), path), nullptr) << path;
}

TEST_F(NativePlayerSettingsTest, ThePcmRateIsASimpleChoiceThePlayerTakes) {
  const auto section = dsd();
  const renderer_pb::ConfigField &rate = *field(section, "output.dsd_pcm_rate");
  EXPECT_EQ(rate.title(), "DSD to PCM rate");
  EXPECT_EQ(rate.type(), renderer_pb::CONFIG_FIELD_TYPE_ENUM);
  EXPECT_EQ(rate.value(), "auto");
  EXPECT_EQ(rate.default_value(), "auto");
  EXPECT_EQ(rate.importance(), renderer_pb::CONFIG_IMPORTANCE_SIMPLE)
      << "in the DSD section, not apart in the expert list";
  EXPECT_EQ(rate.apply(), renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK)
      << "the graph's converter is built with it";
  std::vector<std::string> values;
  for (const renderer_pb::ConfigOption &option : rate.options()) {
    values.push_back(option.value());
    EXPECT_NO_THROW(dsdPcmMultiple(option.value())) << "the player takes it";
  }
  EXPECT_EQ(values, (std::vector<std::string>{"auto", "1x", "2x", "4x", "8x"}));
}

TEST_F(NativePlayerSettingsTest, TheFilterIsASimpleChoiceThePlayerTakes) {
  const auto section = dsd();
  const renderer_pb::ConfigField &filter = *field(section, "output.dsd_filter");
  EXPECT_EQ(filter.title(), "DSD to PCM filter");
  EXPECT_EQ(filter.type(), renderer_pb::CONFIG_FIELD_TYPE_ENUM);
  EXPECT_EQ(filter.value(), "auto");
  EXPECT_EQ(filter.default_value(), "auto");
  EXPECT_EQ(filter.importance(), renderer_pb::CONFIG_IMPORTANCE_SIMPLE);
  EXPECT_EQ(filter.apply(), renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK)
      << "the graph's converter is built with it";
  std::vector<std::string> values;
  for (const renderer_pb::ConfigOption &option : filter.options()) {
    values.push_back(option.value());
    EXPECT_NO_THROW(dsdFilterSetting(option.value())) << "the player takes it";
    EXPECT_FALSE(option.description().empty()) << option.value();
  }
  EXPECT_THAT(values, ::testing::ElementsAre("auto", "30k", "50k", "wide"));
}

TEST_F(NativePlayerSettingsTest, TheDsdLevelIsAnExpertChoiceThatAppliesAtOnce) {
  const auto section = dsd();
  const renderer_pb::ConfigField &level = *field(section, "output.dsd_gain_db");
  EXPECT_EQ(level.title(), "DSD to PCM level");
  EXPECT_EQ(level.type(), renderer_pb::CONFIG_FIELD_TYPE_ENUM);
  EXPECT_EQ(level.value(), "safe");
  EXPECT_EQ(level.default_value(), "safe");
  EXPECT_EQ(level.importance(), renderer_pb::CONFIG_IMPORTANCE_EXPERT);
  EXPECT_EQ(level.apply(), renderer_pb::APPLY_COST_INSTANT)
      << "the output stage ramps to it";
  std::vector<std::string> values;
  for (const renderer_pb::ConfigOption &option : level.options()) {
    values.push_back(option.value());
    EXPECT_NO_THROW(dsdGainDb(option.value())) << "the player takes it";
    EXPECT_FALSE(option.description().empty()) << option.value();
  }
  EXPECT_THAT(values, ::testing::ElementsAre("safe", "0", "6"));
}

TEST_F(NativePlayerSettingsTest, ADsdLevelWriteIsValidatedAndPersisted) {
  ConfigService service{{player_->dsdSettings()}};
  renderer_pb::ConfigUpdate update;
  auto *setting = update.add_settings();
  setting->set_path("output.dsd_gain_db");
  setting->set_value("3");
  renderer_pb::ConfigResult refused;
  service.apply(update, refused);
  ASSERT_EQ(refused.outcomes_size(), 1);
  EXPECT_FALSE(refused.outcomes(0).applied());

  setting->set_value("6");
  renderer_pb::ConfigResult applied;
  service.apply(update, applied);
  ASSERT_EQ(applied.outcomes_size(), 1);
  EXPECT_TRUE(applied.outcomes(0).applied()) << applied.outcomes(0).error();
  EXPECT_EQ(loadSettingsOverrides().at("output.dsd_gain_db"), "6");

  EXPECT_FALSE(player_->dsdSettings()->applyConfig("output.dsd_gain_db", "3",
                                                   error_))
      << "refused here too, not thrown";
  EXPECT_FALSE(error_.empty());
  EXPECT_EQ(loadSettingsOverrides().at("output.dsd_gain_db"), "6");

  saveSettingsOverrides(
      {{"output.device", "null"}, {"output.dsd_gain_db", "3"}});
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(dsd(), "output.dsd_gain_db")->value(), "safe");
}

TEST_F(NativePlayerSettingsTest, TheDsdToPcmKnobsOpenTheirHelpAlike) {
  const auto section = dsd();
  for (const char *path :
       {"output.dsd_pcm_rate", "output.dsd_filter", "output.dsd_gain_db"})
    EXPECT_THAT(field(section, path)->help_details(),
                ::testing::StartsWith("Used when DSD is converted to PCM: "))
        << path;
  EXPECT_THAT(field(section, "output.dsd_mode")->help_details(),
              ::testing::StartsWith("Plays DSF and DSDIFF files"));
}

TEST_F(NativePlayerSettingsTest, AFilterWriteIsValidatedAndPersisted) {
  ConfigService service{{player_->dsdSettings()}};
  renderer_pb::ConfigUpdate update;
  auto *setting = update.add_settings();
  setting->set_path("output.dsd_filter");
  setting->set_value("40k");
  renderer_pb::ConfigResult refused;
  service.apply(update, refused);
  ASSERT_EQ(refused.outcomes_size(), 1);
  EXPECT_FALSE(refused.outcomes(0).applied());

  setting->set_value("wide");
  renderer_pb::ConfigResult applied;
  service.apply(update, applied);
  ASSERT_EQ(applied.outcomes_size(), 1);
  EXPECT_TRUE(applied.outcomes(0).applied()) << applied.outcomes(0).error();
  EXPECT_EQ(loadSettingsOverrides().at("output.dsd_filter"), "wide");

  saveSettingsOverrides({{"output.device", "null"}, {"output.dsd_filter", "40k"}});
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(dsd(), "output.dsd_filter")->value(), "auto");
}

TEST_F(NativePlayerSettingsTest, APcmRateWriteIsValidatedAndPersisted) {
  ConfigService service{{player_->dsdSettings()}};
  renderer_pb::ConfigUpdate update;
  auto *setting = update.add_settings();
  setting->set_path("output.dsd_pcm_rate");
  setting->set_value("3x");
  renderer_pb::ConfigResult refused;
  service.apply(update, refused);
  ASSERT_EQ(refused.outcomes_size(), 1);
  EXPECT_FALSE(refused.outcomes(0).applied());
  EXPECT_FALSE(loadSettingsOverrides().contains("output.dsd_pcm_rate"));

  setting->set_value("1x");
  renderer_pb::ConfigResult applied;
  service.apply(update, applied);
  ASSERT_EQ(applied.outcomes_size(), 1);
  EXPECT_TRUE(applied.outcomes(0).applied()) << applied.outcomes(0).error();
  EXPECT_EQ(field(dsd(), "output.dsd_pcm_rate")->value(), "1x");
  EXPECT_EQ(loadSettingsOverrides().at("output.dsd_pcm_rate"), "1x");
}

TEST_F(NativePlayerDsdTest, ConvertedDsdIsReportedWithItsSignalPath) {
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "pcm", error_)) << error_;
  std::optional<renderer_pb::PlaybackStateChanged> playing;
  // Long enough to be reported playing past the format change's pause.
  for (const auto &state : playToTheEnd(dsf("/long.dsf")))
    if (!playing && state.state() == renderer_pb::PLAYBACK_STATE_PLAYING)
      playing = state;
  ASSERT_TRUE(playing);
  ASSERT_TRUE(playing->has_signal_path());
  const auto steps = stepsOf(*playing);
  ASSERT_GE(steps.size(), 2u);
  EXPECT_EQ(steps[0], "dsd_to_pcm: DSD64 to 176.4 kHz, 30 kHz filter");
  EXPECT_EQ(steps[1], "dsd_gain: +2.8 dB");
  EXPECT_GT(playing->signal_path().latency_ms(), 0.0);
}

TEST_F(NativePlayerDsdTest, ALevelChangeRestatesWhatPlays) {
  // A device that plays in real time, so the track is still on when the level
  // moves.
  const ScopedAlsaConfig alsa{
      "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM
      "\" }\npcm.paced { type kalinka_paced }\n"};
  player_.reset();
  saveSettingsOverrides(
      {{"output.device", "paced"}, {"output.dsd_mode", "pcm"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  recordStates();
  const auto reportedWith = [this](const std::string &step) {
    return [this, step] {
      return std::ranges::any_of(states_, [&step](const auto &state) {
        return state.state() == renderer_pb::PLAYBACK_STATE_PLAYING &&
               std::ranges::count(stepsOf(state), step) > 0;
      });
    };
  };
  player_->setSource(dsf("/long.dsf"));
  ASSERT_TRUE(runUntil(reportedWith("dsd_gain: +2.8 dB")));
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  ASSERT_TRUE(snapshot.has_signal_path());
  EXPECT_EQ(snapshot.signal_path().steps(0).kind(), "dsd_to_pcm");
  states_.clear();

  ASSERT_TRUE(player_->dsdSettings()->applyConfig("output.dsd_gain_db", "6",
                                                  error_))
      << error_;
  EXPECT_TRUE(runUntil(reportedWith("dsd_gain: +6.0 dB")));
  EXPECT_TRUE(stops().empty()) << "no rebuild";
  player_->stop();
  ioc_.poll();
  player_.reset();
}

TEST_F(NativePlayerDsdTest, ClippingIsReportedAsItHappens) {
  const auto began = std::chrono::steady_clock::now();
  const auto reported = eventsPlaying({"/loud.dsf"}, "6");
  const auto lasted = std::chrono::steady_clock::now() - began;

  ASSERT_GE(reported.size(), 1u);
  EXPECT_LE(double(reported.size()),
            std::chrono::duration<double>(lasted).count() * 2 + 1)
      << "a run of clipping at most twice a second";
  uint64_t before = 0;
  for (const auto &[event, heard] : reported) {
    EXPECT_EQ(event.source_token(), "/loud.dsf");
    EXPECT_GT(event.at_unix_ms(), 0);
    ASSERT_EQ(event.kind_case(), renderer_pb::PlaybackEvent::kClipping);
    EXPECT_GT(event.clipping().clipped_samples(), before)
        << "the count since the track began, each time more";
    before = event.clipping().clipped_samples();
  }
}

TEST_F(NativePlayerDsdTest, ATrackThatDoesNotClipReportsNothing) {
  EXPECT_TRUE(eventsPlaying({"/loud.dsf"}, "safe").empty())
      << "the safe level keeps the specified peak under full scale";
}

TEST_F(NativePlayerDsdTest, ClippingReadAheadIsReportedOnceItIsHeard) {
  const auto reported = eventsPlaying({"/silence.dsf", "/loud.dsf"}, "6");
  ASSERT_GE(reported.size(), 1u);
  for (const auto &[event, heard] : reported) {
    EXPECT_EQ(event.source_token(), "/loud.dsf");
    EXPECT_EQ(heard, "/loud.dsf")
        << "a Core drops an event about a source other than the one heard";
  }
}

TEST_F(NativePlayerStreamTest, DisconnectReachesTheServerForThePlayingSource) {
  const ScopedAlsaConfig alsa{
      "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM
      "\" }\npcm.paced { type kalinka_paced fault \"disconnect\" }\n"};
  player_.reset();
  saveSettingsOverrides({{"output.device", "paced"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  const auto states = playToTheEnd(sourceAt("/whole"));
  player_.reset();

  const auto failed = std::ranges::find_if(states, [](const auto &state) {
    return state.state() == renderer_pb::PLAYBACK_STATE_ERROR;
  });
  ASSERT_NE(failed, states.end());
  EXPECT_EQ(failed->error().source(), renderer_pb::ERROR_SOURCE_AUDIO_OUTPUT);
  EXPECT_EQ(failed->error().source_token(), "/whole");
  EXPECT_EQ(failed->error().message(),
            "The audio device is disconnected. Check "
            "its power and cable, then try again.");
  EXPECT_FALSE(failed->has_device_info());
}

TEST_F(NativePlayerStreamTest, PcmPlayedAsDecodedReportsNoEvent) {
  const ScopedAlsaConfig alsa{
      "pcm_type.kalinka_paced { lib \"" KALINKA_PACED_PCM
      "\" }\npcm.paced { type kalinka_paced }\n"};
  player_.reset();
  saveSettingsOverrides({{"output.device", "paced"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  size_t events = 0;
  bool finished = false;
  player_->setStateSink([&](renderer_pb::Envelope &env) {
    events += env.has_playback_event();
    finished = finished || (env.has_playback_state_changed() &&
                            env.playback_state_changed().state() ==
                                renderer_pb::PLAYBACK_STATE_FINISHED);
  });
  player_->setSource(sourceAt("/whole"));
  ASSERT_TRUE(runUntil([&finished] { return finished; }));
  player_->setStateSink({});
  EXPECT_EQ(events, 0u);
  player_.reset();
}

TEST_F(NativePlayerStreamTest,
       DspBypassPreservesSelectionsAcrossPlaybackAndRestart) {
  const auto dir = prefix_ / "var/lib/kalinka-renderer/dsp/fir";
  fs::create_directories(dir);
  for (const auto *name : {"First.wav", "Second.wav"})
    wav_test::write(dir / name, wav_test::file(24, 96000, 2, 8));
  constexpr auto fir = "output.rew_fir_profile";
  ASSERT_TRUE(player_->applyConfig(fir, "First.wav", error_)) << error_;
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.enabled", "true", error_));
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.preamp", "manual", error_));
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.preamp_db", "-4", error_));

  auto expectCorrection = [&](bool firActive, bool preampActive) {
    renderer_pb::Capabilities capabilities;
    player_->fillCapabilities(capabilities);
    const auto &history = capabilities.music_history_by_rate();
    EXPECT_EQ(!history.empty(), firActive);
    if (firActive) {
      ASSERT_TRUE(history.contains(96000));
      EXPECT_LE(history.at(96000), 7u);
      EXPECT_GE(history.at(48000), 639u);
    }
    renderer_pb::StateSnapshot snapshot;
    player_->fillSnapshot(snapshot);
    auto has = [&](std::string_view kind) {
      return std::ranges::any_of(
          snapshot.signal_path().steps(),
          [&](const auto &step) { return step.kind() == kind; });
    };
    EXPECT_EQ(has("fir"), firActive);
    EXPECT_EQ(has("preamp"), preampActive);
    EXPECT_FALSE(anyInterrupted());
  };
  ASSERT_TRUE(playHeld());
  expectCorrection(true, true);
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.bypass", "true", error_));
  expectCorrection(false, false);
  ASSERT_TRUE(player_->applyConfig(fir, "Second.wav", error_)) << error_;
  expectCorrection(false, false);
  player_->stop();
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  ASSERT_TRUE(playHeld());
  expectCorrection(false, false);
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.bypass", "false", error_));
  expectCorrection(true, true);
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.enabled", "false", error_));
  expectCorrection(true, true);
  ASSERT_TRUE(player_->dspSettings()->applyConfig("dsp.preamp_enabled", "false",
                                                  error_));
  expectCorrection(true, false);
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.bypass", "true", error_));
  expectCorrection(false, false);
  ASSERT_TRUE(
      player_->dspSettings()->applyConfig("dsp.bypass", "false", error_));
  expectCorrection(true, false);
  EXPECT_EQ(field(roomCorrection(), fir)->value(), "Second.wav");
  player_->setStateSink({});
}

// The room correction stage carries stereo PCM in float with no filter
// selected; the card has no mixer, so the volume is software, at full.
TEST_F(NativePlayerStreamTest, PcmPlayedAsDecodedIsTracedAsBitPerfect) {
  const auto states = playToTheEnd(sourceAt("/whole"));
  size_t playing = 0;
  for (const auto &state : states) {
    if (state.state() != renderer_pb::PLAYBACK_STATE_PLAYING)
      continue;
    ++playing;
    ASSERT_TRUE(state.has_signal_path());
    std::vector<std::string> kinds;
    for (const auto &step : state.signal_path().steps()) {
      kinds.push_back(step.kind());
      EXPECT_TRUE(step.bit_perfect()) << step.kind() << ": " << step.summary();
    }
    EXPECT_THAT(kinds, ::testing::ElementsAre("float", "volume", "integer"));
  }
  EXPECT_GT(playing, 0u);
}

TEST_F(NativePlayerSettingsTest, DirectOutputIsOffAndComesBeforeTheVolume) {
  const auto section = output();
  const auto at = [&section](const std::string &path) {
    return std::ranges::find(section.fields(), path,
                             &renderer_pb::ConfigField::path) -
           section.fields().begin();
  };
  const auto *direct = field(section, "output.direct_mode");
  ASSERT_NE(direct, nullptr);
  EXPECT_EQ(direct->value(), "false");
  EXPECT_EQ(direct->type(), renderer_pb::CONFIG_FIELD_TYPE_BOOL);
  EXPECT_EQ(direct->apply(), renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK);
  EXPECT_EQ(at("output.direct_mode") + 1, at("output.volume_mode"));
}

TEST_F(NativePlayerSettingsTest, DirectOutputLeavesNothingThatAltersSamples) {
  const auto values = [](const renderer_pb::ConfigField &field) {
    std::vector<std::string> values;
    for (const auto &option : field.options())
      values.push_back(option.value());
    return values;
  };
  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "software", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "pcm", error_)) << error_;
  ASSERT_TRUE(player_->applyConfig("output.direct_mode", "true", error_))
      << error_;

  EXPECT_EQ(field(output(), "output.volume_mode")->value(), "auto");
  EXPECT_THAT(values(*field(output(), "output.volume_mode")),
              ::testing::ElementsAre("auto", "hardware", "fixed"));
  EXPECT_FALSE(player_->applyConfig("output.volume_mode", "software", error_));
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.volume().backend(), renderer_pb::VOLUME_BACKEND_NONE)
      << "a card without a mixer plays at fixed output, not software volume";

  EXPECT_EQ(field(dsd(), "output.dsd_mode")->value(), "auto");
  EXPECT_THAT(values(*field(dsd(), "output.dsd_mode")),
              ::testing::Not(::testing::Contains("pcm")));
  EXPECT_FALSE(player_->applyConfig("output.dsd_mode", "pcm", error_));
  for (const char *path :
       {"output.dsd_pcm_rate", "output.dsd_filter", "output.dsd_gain_db"})
    EXPECT_TRUE(field(dsd(), path)->read_only()) << path;

  const auto room = roomCorrection();
  for (const auto &field : room.fields())
    EXPECT_TRUE(field.read_only()) << field.path();
  EXPECT_FALSE(
      player_->dspSettings()->applyConfig("dsp.bypass", "false", error_));

  renderer_pb::Capabilities capabilities;
  player_->fillCapabilities(capabilities);
  EXPECT_FALSE(capabilities.dsp().dsd_to_pcm());

  ASSERT_TRUE(player_->applyConfig("output.direct_mode", "false", error_))
      << error_;
  EXPECT_TRUE(player_->applyConfig("output.volume_mode", "software", error_))
      << error_;
  EXPECT_FALSE(field(roomCorrection(), "dsp.bypass")->read_only());
}

TEST_F(NativePlayerSettingsTest, OneSaveCanLeaveDirectOutputAndPickSoftwareVolume) {
  ConfigService service({player_});
  for (const bool directFirst : {true, false}) {
    SCOPED_TRACE(directFirst ? "direct first" : "volume first");
    ASSERT_TRUE(player_->applyConfig("output.volume_mode", "auto", error_))
        << error_;
    ASSERT_TRUE(player_->applyConfig("output.direct_mode", "true", error_))
        << error_;
    renderer_pb::ConfigUpdate update;
    const std::pair<const char *, const char *> direct{"output.direct_mode",
                                                       "false"};
    const std::pair<const char *, const char *> volume{"output.volume_mode",
                                                       "software"};
    for (const auto &[path, value] : directFirst ? std::array{direct, volume}
                                                 : std::array{volume, direct}) {
      auto *setting = update.add_settings();
      setting->set_path(path);
      setting->set_value(value);
    }
    renderer_pb::ConfigResult result;
    service.apply(update, result);
    ASSERT_EQ(result.outcomes_size(), 2);
    for (const auto &outcome : result.outcomes())
      EXPECT_TRUE(outcome.applied()) << outcome.path() << ": " << outcome.error();
    EXPECT_EQ(field(output(), "output.volume_mode")->value(), "software");
  }
}

TEST_F(NativePlayerStreamTest, DirectOutputPlaysPcmWithNothingInTheWay) {
  ASSERT_TRUE(player_->applyConfig("output.direct_mode", "true", error_))
      << error_;
  size_t playing = 0;
  for (const auto &state : playToTheEnd(sourceAt("/whole"))) {
    if (state.state() != renderer_pb::PLAYBACK_STATE_PLAYING)
      continue;
    ++playing;
    EXPECT_FALSE(state.has_signal_path())
        << state.signal_path().ShortDebugString();
  }
  EXPECT_GT(playing, 0u);
}

TEST_F(NativePlayerDsdTest, DirectOutputNeverConvertsDsd) {
  ASSERT_TRUE(player_->applyConfig("output.direct_mode", "true", error_))
      << error_;
  std::optional<std::string> refusal;
  for (const auto &state : playToTheEnd(dsf())) {
    if (state.state() == renderer_pb::PLAYBACK_STATE_ERROR)
      refusal = state.error().message();
    EXPECT_FALSE(state.has_device_info())
        << "opened at " << state.device_info().format().sample_rate_hz();
  }
  ASSERT_TRUE(refusal);
  EXPECT_THAT(*refusal, ::testing::HasSubstr(DSD_DIRECT_ERROR));
}

TEST_F(NativePlayerDsdTest, ThePcmRateReachesTheConverter) {
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "pcm", error_)) << error_;
  EXPECT_EQ(playedAt(), 176400u) << "automatic";
  ASSERT_TRUE(player_->applyConfig("output.dsd_pcm_rate", "1x", error_))
      << error_;
  EXPECT_EQ(playedAt(), 44100u);
}

TEST_F(NativePlayerDsdTest, TheFilterReachesTheConverter) {
  const fs::path capture = prefix_ / "written.raw";
  const ScopedAlsaConfig alsa{"pcm.capture { type file slave.pcm { type null } "
                              "file \"" +
                              capture.string() + "\" format raw }\n"};
  player_.reset();
  saveSettingsOverrides(
      {{"output.device", "capture"}, {"output.dsd_mode", "pcm"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  // Only the start is compared: how a stop meets the end of a run is not.
  const auto start = [&](size_t bytes) {
    for (const auto &state : playToTheEnd(dsf("/noise.dsf")))
      EXPECT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
          << state.error().message();
    std::ifstream in(capture, std::ios::binary);
    std::vector<char> written{std::istreambuf_iterator<char>(in), {}};
    written.resize(std::min(written.size(), bytes));
    return written;
  };
  const auto automatic = start(SIZE_MAX);
  ASSERT_GT(automatic.size(), 1000u);
  const size_t compared = automatic.size() / 2;
  const std::vector<char> first(automatic.begin(),
                                automatic.begin() + compared);

  ASSERT_TRUE(player_->applyConfig("output.dsd_filter", "30k", error_))
      << error_;
  EXPECT_TRUE(start(compared) == first) << "DSD64's own filter";
  ASSERT_TRUE(player_->applyConfig("output.dsd_filter", "wide", error_))
      << error_;
  const auto wide = start(compared);
  EXPECT_EQ(wide.size(), compared);
  EXPECT_FALSE(wide == first);
  player_.reset();
}

TEST_F(NativePlayerSettingsTest, InvalidPersistedPcmRateUsesAutomatic) {
  saveSettingsOverrides(
      {{"output.device", "null"}, {"output.dsd_pcm_rate", "3x"}});
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(dsd(), "output.dsd_pcm_rate")->value(), "auto");
}

TEST_F(NativePlayerSettingsTest, StallTimeoutWritesGoThroughTheNetworkSection) {
  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.stall_timeout_s", "60", error_))
      << error_;

  EXPECT_EQ(network().fields(0).value(), "60");
  EXPECT_EQ(loadSettingsOverrides().at("network.stall_timeout_s"), "60");
}

TEST_F(NativePlayerSettingsTest, ASectionRefusesAnotherSectionsSetting) {
  EXPECT_FALSE(player_->networkSettings()->applyConfig("buffers.flac",
                                                       "2000000", error_));
  EXPECT_EQ(error_, "unknown setting");
  EXPECT_FALSE(player_->bufferSettings()->applyConfig(
      "network.stall_timeout_s", "60", error_));

  EXPECT_EQ(field(buffers(), "buffers.flac")->value(), "1536000");
  EXPECT_EQ(network().fields(0).value(), "15");
}

TEST_F(NativePlayerStreamTest, TheGraphWaitsOnAStallForTheConfiguredTime) {
  // Under the service's 5 s minimum, so four stalls fit in the 20 s deadline.
  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.stall_timeout_s", "1", error_))
      << error_;
  std::optional<renderer_pb::PlaybackStateChanged> failed;
  player_->setStateSink([&failed](renderer_pb::Envelope &env) {
    if (!failed && env.has_playback_state_changed() &&
        env.playback_state_changed().state() ==
            renderer_pb::PLAYBACK_STATE_ERROR) {
      failed = env.playback_state_changed();
    }
  });

  player_->setSource(sourceAt("/stall"));

  ASSERT_TRUE(runUntil([&failed] { return failed.has_value(); }));
  EXPECT_EQ(failed->error().source(), renderer_pb::ERROR_SOURCE_HTTP_STREAM);
  EXPECT_THAT(failed->error().message(),
              ::testing::HasSubstr("Nothing received for 1 s"));
}

TEST_F(NativePlayerSettingsTest, WhatTheGraphReadsPerStreamAppliesAtOnce) {
  for (const renderer_pb::ConfigSection &section : {buffers(), network()}) {
    for (const renderer_pb::ConfigField &knob : section.fields()) {
      EXPECT_EQ(knob.apply(), renderer_pb::APPLY_COST_INSTANT) << knob.path();
    }
  }
  const renderer_pb::ConfigSection sink = output();
  for (const char *path :
       {"output.device", "output.latency_ms", "output.period_ms",
        "output.format_change_delay_ms", "output.reopen_on_format_change"}) {
    EXPECT_EQ(field(sink, path)->apply(),
              renderer_pb::APPLY_COST_INTERRUPTS_PLAYBACK)
        << path;
  }
}

TEST_F(NativePlayerStreamTest, NewStreamsUseTheConfiguredRedirectLimit) {
  std::optional<renderer_pb::PlaybackStateChanged> failed;
  player_->setStateSink([&failed](renderer_pb::Envelope &env) {
    if (!failed && env.has_playback_state_changed() &&
        env.playback_state_changed().state() ==
            renderer_pb::PLAYBACK_STATE_ERROR) {
      failed = env.playback_state_changed();
    }
  });
  size_t requests = 0;
  for (int limit : {0, 1, 5}) {
    SCOPED_TRACE(limit);
    ASSERT_TRUE(player_->networkSettings()->applyConfig(
        "network.max_redirects", std::to_string(limit), error_)) << error_;
    failed.reset();
    player_->setSource(sourceAt("/redirect-loop"));

    ASSERT_TRUE(runUntil([&failed] { return failed.has_value(); }));
    EXPECT_EQ(failed->error().source(), renderer_pb::ERROR_SOURCE_HTTP_STREAM);
    EXPECT_THAT(failed->error().message(), ::testing::HasSubstr("redirect"));
    requests += limit + 1;
    EXPECT_EQ(server_.requestsTo("/redirect-loop"), requests);
  }
}

TEST_F(NativePlayerStreamTest, AStreamKnobLeavesThePlayingTrackAlone) {
  std::vector<renderer_pb::PlaybackState> states;
  player_->setStateSink([&states](renderer_pb::Envelope &env) {
    if (env.has_playback_state_changed()) {
      states.push_back(env.playback_state_changed().state());
    }
  });
  const auto reached = [&states](renderer_pb::PlaybackState state) {
    return [&states, state] { return std::ranges::count(states, state) > 0; };
  };
  // Held after its first bytes, so the track is still on when the knobs move.
  player_->setSource(sourceAt("/held"));
  ASSERT_TRUE(runUntil(reached(renderer_pb::PLAYBACK_STATE_PLAYING)));
  states.clear();

  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.stall_timeout_s", "60", error_))
      << error_;
  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.max_redirects", "5", error_)) << error_;
  ASSERT_TRUE(player_->bufferSettings()->applyConfig("buffers.flac", "2000000",
                                                     error_))
      << error_;
  server_.release();

  EXPECT_TRUE(runUntil(reached(renderer_pb::PLAYBACK_STATE_FINISHED)));
  EXPECT_EQ(std::ranges::count(states, renderer_pb::PLAYBACK_STATE_STOPPED), 0);
  EXPECT_EQ(network().fields(0).value(), "60");
  EXPECT_EQ(field(network(), "network.max_redirects")->value(), "5");
  EXPECT_EQ(field(buffers(), "buffers.flac")->value(), "2000000");
}

TEST_F(NativePlayerStreamTest, ADsdLevelChangeLeavesThePlayingTrackAlone) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->dsdSettings()->applyConfig("output.dsd_gain_db", "0",
                                                  error_))
      << error_;
  server_.release();

  EXPECT_TRUE(runUntil([this] {
    return std::ranges::any_of(states_, [](const auto &state) {
      return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED;
    });
  }));
  EXPECT_TRUE(stops().empty()) << "no rebuild";
}

// Only the Core can put the track back, so the stop must say it may.
TEST_F(NativePlayerStreamTest,
       ADeviceChangeWhilePlayingReportsOneInterruptedStop) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->applyConfig("output.device", "default", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
  EXPECT_FALSE(stops().front().has_source_token());
}

// One update can carry several settings, each rebuilding the graph.
TEST_F(NativePlayerStreamTest, RebuildsInARowReportOneInterruptedStop) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig("output.period_ms", "50", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
}

// A latency the graph cannot read fails its build as a card that will not open
// does; the service refuses it before it would ever get this far.
TEST_F(NativePlayerStreamTest, AGraphThatCannotBeBuiltStillReportsTheStop) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "unreadable", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
}

TEST_F(NativePlayerStreamTest, ARebuildAfterAFailedOneReportsOneStop) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "unreadable", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
}

// The level may move with the stage that sets it, so the track the Core plays
// again starts under the ceiling.
TEST_F(NativePlayerStreamTest, AVolumeModeChangeWhilePlayingInterruptsUnderTheCeiling) {
  ASSERT_TRUE(playHeld());
  player_->setVolume(80);

  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "software", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_LE(snapshot.volume().current(), 30u);
}

// A rebuilt graph's software volume starts at full.
TEST_F(NativePlayerStreamTest, ARebuildAfterAVolumeModeChangeKeepsItsLevel) {
  ASSERT_TRUE(playHeld());
  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "software", error_))
      << error_;
  player_->setVolume(20);

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.volume().current(), 20u);
  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  EXPECT_TRUE(anyInterrupted());
}

TEST_F(NativePlayerStreamTest, ARefusedVolumeModeLeavesTheOldOneInForce) {
  // No ceiling can be read from it, so none can be held to.
  ASSERT_TRUE(player_->applyConfig("output.session_start_volume_ceiling_percent",
                                   "500", error_));
  ASSERT_TRUE(playHeld());

  EXPECT_FALSE(player_->applyConfig("output.volume_mode", "software", error_));

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.volume().control_mode(), "auto");
  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  EXPECT_FALSE(anyInterrupted());
}

// Full level waits for someone to press play, even after a rebuild.
TEST_F(NativePlayerStreamTest, ChangingToFixedOutputIsAPlainStop) {
  for (const bool rebuilt : {false, true}) {
    SCOPED_TRACE(rebuilt);
    ASSERT_TRUE(player_->applyConfig("output.volume_mode", "auto", error_));
    ASSERT_TRUE(playHeld());

    if (rebuilt) {
      ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
          << error_;
    }
    ASSERT_TRUE(player_->applyConfig("output.volume_mode", "fixed", error_))
        << error_;

    ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
    settle();
    EXPECT_FALSE(anyInterrupted());
  }
}

// The Core takes a stop to mean that nothing it sent is left to start.
TEST_F(NativePlayerStreamTest, AStopForFixedOutputDropsTheNextSourceToo) {
  ASSERT_TRUE(playHeld());
  renderer_pb::Source next = sourceAt("/held");
  next.set_source_token("next");
  player_->enqueueSource(next);

  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "fixed", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  EXPECT_EQ(states_.back().state(), renderer_pb::PLAYBACK_STATE_STOPPED);
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.queued_source_tokens_size(), 0);
  EXPECT_FALSE(snapshot.has_current_source());
}

TEST_F(NativePlayerStreamTest, AVolumeModeChangeAfterARebuildStaysInterrupted) {
  ASSERT_TRUE(playHeld());

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;
  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "software", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_TRUE(stops().front().interrupted());
}

TEST_F(NativePlayerStreamTest, ARebuildWithNothingOnAirIsAPlainStop) {
  recordStates();
  // The STOPPED the graph rests in, so the rebuild's is the only one left.
  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  states_.clear();

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_FALSE(stops().front().interrupted());
}

// The mark is the rebuild's alone: a stop the Core asked for plays nothing
// back, even right after an interrupted one.
TEST_F(NativePlayerStreamTest, AStopIsPlainEvenAfterAnInterruptedOne) {
  ASSERT_TRUE(playHeld());
  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "200", error_))
      << error_;
  ASSERT_TRUE(runUntil([this] { return anyInterrupted(); }));
  ASSERT_TRUE(playHeld());

  player_->stop();

  ASSERT_TRUE(runUntil([this] { return !stops().empty(); }));
  settle();
  ASSERT_EQ(stops().size(), 1u);
  EXPECT_FALSE(stops().front().interrupted());
}

TEST_F(NativePlayerStreamTest, NeitherAnEndNorAFailureIsInterrupted) {
  // Under the service's 5 s minimum, so the stall fails within the deadline.
  ASSERT_TRUE(player_->networkSettings()->applyConfig(
      "network.stall_timeout_s", "1", error_))
      << error_;
  for (const auto &[path, ending] :
       {std::pair{"/ranged", renderer_pb::PLAYBACK_STATE_FINISHED},
        std::pair{"/stall", renderer_pb::PLAYBACK_STATE_ERROR}}) {
    SCOPED_TRACE(path);
    const auto states = playToTheEnd(sourceAt(path));
    ASSERT_TRUE(std::ranges::any_of(states, [ending](const auto &state) {
      return state.state() == ending;
    }));
    EXPECT_TRUE(std::ranges::none_of(
        states, [](const auto &state) { return state.interrupted(); }));
  }
}

TEST_F(NativePlayerSettingsTest, AStoredValueItsKnobWouldRefuseIsIgnored) {
  player_.reset();
  saveSettingsOverrides({{"output.device", "null"},
                         {"network.stall_timeout_s", "0"},
                         {"network.max_redirects", "-1"},
                         {"buffers.flac", "-1"},
                         {"buffers.mpeg", "lots"},
                         {"output.reopen_on_format_change", "maybe"},
                         {"output.latency_ms", "250"}});

  player_ = std::make_shared<NativePlayer>(ioc_);

  EXPECT_EQ(network().fields(0).value(), "15");
  EXPECT_EQ(field(network(), "network.max_redirects")->value(), "3");
  EXPECT_EQ(field(buffers(), "buffers.flac")->value(), "1536000");
  EXPECT_EQ(field(buffers(), "buffers.mpeg")->value(), "768000");
  const renderer_pb::ConfigSection sink = output();
  EXPECT_EQ(field(sink, "output.reopen_on_format_change")->value(), "false");
  EXPECT_EQ(field(sink, "output.latency_ms")->value(), "250");
  EXPECT_EQ(field(sink, "output.device")->value(), "null");
}

TEST_F(NativePlayerSettingsTest, CodecBuffersCanBeConfiguredAndPersisted) {
  auto section = player_->bufferSettings();
  for (const char *key : {"buffers.vorbis", "buffers.musepack"}) {
    SCOPED_TRACE(key);
    ASSERT_TRUE(section->applyConfig(key, "200000", error_)) << error_;
    EXPECT_EQ(field(buffers(), key)->value(), "200000");
    EXPECT_EQ(loadSettingsOverrides().at(key), "200000");
  }
}

TEST_F(NativePlayerSettingsTest, DsdBufferIsPersistedAndReachesTheNextTrack) {
  ASSERT_TRUE(player_->bufferSettings()->applyConfig("buffers.dsd", "200000",
                                                     error_))
      << error_;

  const renderer_pb::ConfigSection section = buffers();
  const renderer_pb::ConfigField *knob = field(section, "buffers.dsd");
  ASSERT_NE(knob, nullptr);
  EXPECT_EQ(knob->value(), "200000");
  EXPECT_EQ(knob->apply(), renderer_pb::APPLY_COST_INSTANT);
  EXPECT_EQ(loadSettingsOverrides().at("buffers.dsd"), "200000");
}

TEST_F(NativePlayerSettingsTest,
       DsdNetworkBufferIsPersistedAndReachesTheNextTrack) {
  EXPECT_EQ(field(buffers(), "buffers.network_dsd")->value(), "4096000");
  ASSERT_TRUE(player_->bufferSettings()->applyConfig("buffers.network_dsd",
                                                     "8192000", error_))
      << error_;

  const renderer_pb::ConfigSection section = buffers();
  const renderer_pb::ConfigField *knob = field(section, "buffers.network_dsd");
  ASSERT_NE(knob, nullptr);
  EXPECT_EQ(knob->value(), "8192000");
  EXPECT_EQ(knob->apply(), renderer_pb::APPLY_COST_INSTANT);
  EXPECT_EQ(loadSettingsOverrides().at("buffers.network_dsd"), "8192000");
}

TEST_F(NativePlayerSettingsTest, SupportedSourcesPlayThroughTheProtocolAdapter) {
  using namespace std::chrono_literals;
  struct SourceCase {
    const char *mime;
    const char *name;
    const char *fixture = "ladder.ogg";
    unsigned rate = 22050;
  };
  const SourceCase cases[] = {
      {"audio/ogg", "track"},
      {"application/ogg", "track"},
      {"audio/vorbis", "track"},
      {"audio/x-vorbis+ogg", "track"},
      {"audio/x-vorbis", "track"},
      {"audio/x-ogg", "track"},
      {"application/x-ogg", "track"},
      {"Audio/Ogg; codecs=vorbis", "track.flac"},
      {"ogg", "track"},
      {"vorbis", "track"},
      {"", "track.ogg"},
      {"", "track.oga"},
      {"application/octet-stream", "track.OGG"},
      // A literal query in a local filename lets the adapter's URL suffix
      // handling be exercised without a remote server or signed URL.
      {"", "track.OGA?token=opaque#fragment"},
      {"audio/flac", "track", "ladder.flac"},
      {"audio/x-flac", "track", "ladder.flac"},
      {"application/x-flac", "track", "ladder.flac"},
      {"flac", "track", "ladder.flac"},
      {" Audio/FLAC ; rate=22050", "track.mp3", "ladder.flac"},
      {"", "track.flac", "ladder.flac"},
      {"application/octet-stream", "track.FLAC?token=opaque#fragment", "ladder.flac"},
      {"audio/mpeg", "track", "ladder.mp3"},
      {"audio/mp3", "track", "ladder.mp3"},
      {"audio/x-mp3", "track", "ladder.mp3"},
      {"audio/x-mpeg", "track", "ladder.mp3"},
      {"audio/mpeg3", "track", "ladder.mp3"},
      {"audio/x-mpeg-3", "track", "ladder.mp3"},
      {"mpeg", "track", "ladder.mp3"},
      {"mp3", "track", "ladder.mp3"},
      {"", "track.mp3", "ladder.mp3"},
      {"application/octet-stream", "track.MP3?token=opaque#fragment", "ladder.mp3"},
      {"audio/wav", "track", "generated.wav"},
      {"audio/x-wav", "track", "generated.wav"},
      {"audio/wave", "track", "generated.wav"},
      {"audio/vnd.wave", "track", "generated.wav"},
      {" Audio/WAV ; rate=22050", "track.mp3", "generated.wav"},
      {"wav", "track", "generated.wav"},
      {"", "track.wav", "generated.wav"},
      {"", "track.wave", "generated.wav"},
      {"application/octet-stream", "track.WAV?token=opaque#fragment", "generated.wav"},
      // Musepack has no 22050 Hz mode.
      {"audio/x-musepack", "track", "ladder.mpc", 44100},
      {"audio/musepack", "track", "ladder.mpc", 44100},
      {"audio/x-mpc", "track", "ladder.mpc", 44100},
      {"musepack", "track", "ladder.mpc", 44100},
      {"mpc", "track", "ladder.mpc", 44100},
      {"", "track.mpc", "ladder.mpc", 44100},
      {"application/octet-stream", "track.MPC?token=opaque#fragment", "ladder.mpc", 44100},
      {"", "track.mp+", "ladder.mpc", 44100},
      {"", "track.MPP", "ladder.mpc", 44100},
      {"", "track.mp%2B?token=opaque", "ladder.mpc", 44100},
  };
  auto work = boost::asio::make_work_guard(ioc_);
  for (const auto &test : cases) {
    SCOPED_TRACE(std::string(test.mime) + " " + test.name);
    const auto path = prefix_ / test.name;
    if (std::string(test.fixture) == "generated.wav")
      wav_test::write(path, wav_test::file(24, 22050, 2, 22050 * 3));
    else
      fs::copy_file(fs::path(KALINKA_TEST_DATA_DIR) / test.fixture, path,
                    fs::copy_options::overwrite_existing);
    std::vector<renderer_pb::PlaybackStateChanged> states;
    player_->setStateSink([&](renderer_pb::Envelope &env) {
      if (env.has_playback_state_changed()) {
        states.push_back(env.playback_state_changed());
      }
    });
    renderer_pb::Source source;
    source.set_uri("file://" + path.string());
    source.set_mime_type(test.mime);
    source.set_source_token(test.name);
    source.set_start_offset_ms(2000);
    player_->setSource(source);
    const auto finished = [&] {
      return std::any_of(states.begin(), states.end(), [](const auto &state) {
        return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED ||
               state.state() == renderer_pb::PLAYBACK_STATE_ERROR;
      });
    };
    ioc_.restart();
    const auto deadline = std::chrono::steady_clock::now() + 5s;
    while (!finished() && std::chrono::steady_clock::now() < deadline) {
      ioc_.run_for(10ms);
    }
    player_->setStateSink({});
    player_->stop();
    EXPECT_TRUE(
        std::any_of(states.begin(), states.end(), [&test](const auto &state) {
          return state.state() == renderer_pb::PLAYBACK_STATE_PLAYING &&
                 state.has_format() &&
                 state.format().sample_rate_hz() == test.rate &&
                 state.position_ms() >= 2000;
        }));
    EXPECT_TRUE(
        std::any_of(states.begin(), states.end(), [](const auto &state) {
          return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED;
        }));
    for (const auto &state : states) {
      EXPECT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
          << state.error().message();
    }
    // Deliver the stop before installing the next source's event recorder.
    ioc_.poll();
  }
}

TEST_F(NativePlayerStreamTest, SpeakerTestToneNeedsNoStreamFormat) {
  std::vector<renderer_pb::PlaybackState> states;
  player_->setStateSink([&](renderer_pb::Envelope &env) {
    if (env.has_playback_state_changed()) {
      states.push_back(env.playback_state_changed().state());
    }
  });
  renderer_pb::Source source;
  source.set_source_token("speaker-test");
  source.set_uri("tone://both?duration_ms=1000");
  player_->setSource(source);
  EXPECT_TRUE(runUntil([&] {
    return std::ranges::count(states, renderer_pb::PLAYBACK_STATE_FINISHED) >
               0 ||
           std::ranges::count(states, renderer_pb::PLAYBACK_STATE_ERROR) > 0;
  }));
  EXPECT_GT(std::ranges::count(states, renderer_pb::PLAYBACK_STATE_PLAYING), 0);
  EXPECT_GT(std::ranges::count(states, renderer_pb::PLAYBACK_STATE_FINISHED),
            0);
  EXPECT_EQ(std::ranges::count(states, renderer_pb::PLAYBACK_STATE_ERROR), 0);
  player_->setStateSink({});
}

TEST_F(NativePlayerStreamTest, CuePlaybackReportsTheTrackTimeline) {
  LocalHttpServer disc(testFile("tone440.flac"));
  renderer_pb::Source source;
  source.set_uri(disc.url("/ranged"));
  source.set_mime_type("audio/flac");
  source.set_source_token("track2");
  source.set_start_offset_ms(100);
  auto *range = source.mutable_frame_range();
  range->set_sample_rate_hz(44100);
  range->set_start_frame(12345);
  range->set_end_frame(12345 + 22050);
  bool played = false;
  for (const auto &state : playToTheEnd(source)) {
    ASSERT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
        << state.error().message();
    if (state.state() == renderer_pb::PLAYBACK_STATE_PLAYING) {
      played = true;
      EXPECT_EQ(state.source_token(), "track2");
      EXPECT_EQ(state.duration_ms(), 500u);
      EXPECT_GE(state.position_ms(), 100u);
      EXPECT_LE(state.position_ms(), 500u);
    }
  }
  EXPECT_TRUE(played);
}

TEST_F(NativePlayerStreamTest, DashMimeAndSuffixPlayThroughTheNativeRenderer) {
  auto bodies = dashFixtures(24);
  bodies["/opaque-asset"] = bodies.at("/manifest.mpd");
  LocalHttpServer dash(std::move(bodies));
  for (const auto &[mime, path] : {
           std::pair{"application/dash+xml", "/opaque-asset"},
           std::pair{"", "/manifest.mpd"}}) {
    SCOPED_TRACE(mime);
    renderer_pb::Source source;
    source.set_uri(dash.url(path));
    source.set_mime_type(mime);
    source.set_source_token(path);
    source.set_start_offset_ms(500);
    const auto states = playToTheEnd(source);
    EXPECT_TRUE(std::ranges::any_of(states, [](const auto &state) {
      return state.state() == renderer_pb::PLAYBACK_STATE_PLAYING &&
             state.format().sample_rate_hz() == 96000 &&
             state.format().bits_per_sample() == 24 &&
             state.position_ms() >= 500;
    }));
    EXPECT_TRUE(std::ranges::any_of(states, [](const auto &state) {
      return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED;
    }));
    for (const auto &state : states)
      EXPECT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
          << state.error().message();
  }
}

TEST_F(NativePlayerStreamTest,
       AacMimesAndSuffixesPlayThroughTheNativeRenderer) {
  const auto text = [](const std::vector<uint8_t> &bytes) {
    return std::string(bytes.begin(), bytes.end());
  };
  LocalHttpServer aac({{"/asset", text(aacFixture("tones.m4a"))},
                       {"/track.m4a", text(aacFixture("tones-index-last.m4a"))},
                       {"/radio", text(aacFixture("tones.aac"))},
                       {"/track.aac", text(aacFixture("tones.aac"))}});
  for (const auto &[mime, path] :
       {std::pair{"audio/mp4", "/asset"}, std::pair{"audio/x-m4a", "/asset"},
        std::pair{"", "/track.m4a"}, std::pair{"audio/aacp", "/radio"},
        std::pair{"", "/track.aac"}}) {
    SCOPED_TRACE(std::string(mime) + " " + path);
    renderer_pb::Source source;
    source.set_uri(aac.url(path));
    source.set_mime_type(mime);
    source.set_source_token(path);
    const auto states = playToTheEnd(source);
    EXPECT_TRUE(std::ranges::any_of(states, [](const auto &state) {
      return state.state() == renderer_pb::PLAYBACK_STATE_PLAYING &&
             state.format().sample_rate_hz() == 44100 &&
             state.format().bits_per_sample() == 16;
    }));
    EXPECT_TRUE(std::ranges::any_of(states, [](const auto &state) {
      return state.state() == renderer_pb::PLAYBACK_STATE_FINISHED;
    }));
    for (const auto &state : states)
      EXPECT_NE(state.state(), renderer_pb::PLAYBACK_STATE_ERROR)
          << state.error().message();
  }
}

TEST_F(NativePlayerStreamTest, UnsupportedSourcesFailBeforeOpeningTheStream) {
  ASSERT_TRUE(player_->applyConfig("output.dsd_mode", "disabled", error_));
  struct SourceCase {
    const char *mime;
    const char *path;
    const char *error = "Unsupported stream format";
  };
  const SourceCase cases[] = {
      {"audio/opus", "/whole"},
      {"audio/opus", "/track.flac"},
      {"audio/mpeg4", "/whole"},
      {"audio/not-flac", "/whole"},
      {"", "/whole"},
      {"application/octet-stream", "/whole?name=track.flac"},
      {"audio/x-dsf", "/whole",
       "DSD playback is disabled in renderer settings"},
      {"", "/track.dff", "DSD playback is disabled in renderer settings"},
  };
  for (const auto &test : cases) {
    SCOPED_TRACE(std::string(test.mime) + " " + test.path);
    std::vector<renderer_pb::PlaybackStateChanged> states;
    player_->setStateSink([&](renderer_pb::Envelope &env) {
      if (env.has_playback_state_changed()) {
        states.push_back(env.playback_state_changed());
      }
    });
    auto source = sourceAt(test.path);
    source.set_mime_type(test.mime);
    player_->setSource(source);
    EXPECT_TRUE(runUntil([&] {
      return std::any_of(states.begin(), states.end(), [](const auto &state) {
        return state.state() == renderer_pb::PLAYBACK_STATE_ERROR ||
               state.state() == renderer_pb::PLAYBACK_STATE_FINISHED;
      });
    }));
    renderer_pb::StateSnapshot snapshot;
    player_->fillSnapshot(snapshot);
    EXPECT_EQ(snapshot.playback_state(), renderer_pb::PLAYBACK_STATE_ERROR);
    EXPECT_EQ(snapshot.error().source(), renderer_pb::ERROR_SOURCE_DECODER);
    EXPECT_EQ(snapshot.error().message(), test.error);
    EXPECT_EQ(snapshot.current_source().source_token(), source.source_token());
    EXPECT_FALSE(snapshot.position_valid());
    EXPECT_TRUE(
        std::any_of(states.begin(), states.end(), [&](const auto &state) {
          return state.state() == renderer_pb::PLAYBACK_STATE_ERROR &&
                 state.source_token() == source.source_token() &&
                 state.error().message() == test.error;
        }));
    EXPECT_EQ(server_.requestsTo(test.path), 0);
    player_->setStateSink({});
    player_->stop();
    ioc_.poll();
  }
}

TEST_F(NativePlayerStreamTest, QueuedUnsupportedSourceReportsItsOwnErrorAndRecovers) {
  std::vector<renderer_pb::PlaybackStateChanged> states;
  player_->setStateSink([&](renderer_pb::Envelope &env) {
    if (env.has_playback_state_changed()) {
      states.push_back(env.playback_state_changed());
    }
  });
  const auto reached = [&](const std::string &token,
                           renderer_pb::PlaybackState wanted) {
    return std::any_of(states.begin(), states.end(), [&](const auto &state) {
      return state.source_token() == token && state.state() == wanted;
    });
  };
  player_->setSource(sourceAt("/held"));
  EXPECT_TRUE(runUntil(
      [&] { return reached("/held", renderer_pb::PLAYBACK_STATE_PLAYING); }));
  auto unsupported = sourceAt("/whole");
  unsupported.set_mime_type("audio/opus");
  player_->enqueueSource(unsupported);
  ioc_.run_for(std::chrono::milliseconds(100));
  EXPECT_FALSE(reached("/whole", renderer_pb::PLAYBACK_STATE_ERROR));
  EXPECT_EQ(server_.requestsTo("/whole"), 0);

  server_.release();
  EXPECT_TRUE(runUntil(
      [&] { return reached("/whole", renderer_pb::PLAYBACK_STATE_ERROR); }));
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.current_source().source_token(), "/whole");
  EXPECT_EQ(snapshot.error().message(), "Unsupported stream format");

  player_->setSource(sourceAt("/ranged"));
  EXPECT_TRUE(runUntil([&] {
    return reached("/ranged", renderer_pb::PLAYBACK_STATE_FINISHED);
  }));
  EXPECT_TRUE(reached("/ranged", renderer_pb::PLAYBACK_STATE_PLAYING));
  EXPECT_FALSE(reached("/ranged", renderer_pb::PLAYBACK_STATE_ERROR));
  player_->setStateSink({});
}

TEST_F(NativePlayerSettingsTest, ANegativeSizeIsRefusedRatherThanStored) {
  EXPECT_FALSE(player_->applyConfig("buffers.flac", "-1", error_));
  EXPECT_EQ(error_, "must not be negative");

  EXPECT_EQ(field(buffers(), "buffers.flac")->value(), "1536000");
  EXPECT_FALSE(loadSettingsOverrides().contains("buffers.flac"));
}

TEST_F(NativePlayerSettingsTest, ADraggedKnobSaysWhatItAccepts) {
  const renderer_pb::ConfigSection section = output();

  const renderer_pb::ConfigField *latency = field(section, "output.latency_ms");
  ASSERT_NE(latency, nullptr);
  ASSERT_TRUE(latency->has_range());

  EXPECT_EQ(latency->unit(), "ms");
  EXPECT_EQ(latency->widget(), renderer_pb::CONFIG_WIDGET_SLIDER);
  EXPECT_EQ(latency->range().min(), 20);
  EXPECT_EQ(latency->range().max(), 1000);
  EXPECT_EQ(latency->range().step(), 10);
  EXPECT_GE(std::stoll(latency->default_value()), latency->range().min());
  EXPECT_LE(std::stoll(latency->default_value()), latency->range().max());
}

TEST_F(NativePlayerSettingsTest, ABufferIsBoundedButTyped) {
  const renderer_pb::ConfigSection section = buffers();
  for (const renderer_pb::ConfigField &knob : section.fields()) {
    ASSERT_TRUE(knob.has_range()) << knob.path();
    EXPECT_EQ(knob.widget(), renderer_pb::CONFIG_WIDGET_NUMBER) << knob.path();
    EXPECT_EQ(knob.unit(), "bytes") << knob.path();
    EXPECT_GE(std::stoll(knob.default_value()), knob.range().min())
        << knob.path();
    EXPECT_LE(std::stoll(knob.default_value()), knob.range().max())
        << knob.path();
  }
}

TEST_F(NativePlayerSettingsTest, ABoolKnobDeclaresNoRange) {
  const renderer_pb::ConfigSection section = output();

  const renderer_pb::ConfigField *reopen =
      field(section, "output.reopen_on_format_change");
  ASSERT_NE(reopen, nullptr);

  EXPECT_FALSE(reopen->has_range());
  EXPECT_EQ(reopen->widget(), renderer_pb::CONFIG_WIDGET_UNSPECIFIED);
  EXPECT_TRUE(reopen->unit().empty());
}

TEST_F(NativePlayerSettingsTest, TheEdgesOfTheRangeAreAccepted) {
  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "20", error_))
      << error_;
  EXPECT_EQ(field(output(), "output.latency_ms")->value(), "20");

  ASSERT_TRUE(player_->applyConfig("output.latency_ms", "1000", error_))
      << error_;
  EXPECT_EQ(field(output(), "output.latency_ms")->value(), "1000");
}

TEST_F(NativePlayerSettingsTest,
       SessionStartVolumeCeilingIsConfigurablePerRenderer) {
  const renderer_pb::ConfigSection initial = output();
  const renderer_pb::ConfigField *ceiling =
      field(initial, "output.session_start_volume_ceiling_percent");
  ASSERT_NE(ceiling, nullptr);
  EXPECT_EQ(ceiling->value(), "30");
  EXPECT_EQ(ceiling->default_value(), "30");
  ASSERT_TRUE(ceiling->has_range());
  EXPECT_EQ(ceiling->range().min(), 0);
  EXPECT_EQ(ceiling->range().max(), 100);
  EXPECT_EQ(ceiling->apply(), renderer_pb::APPLY_COST_INSTANT);

  ASSERT_TRUE(player_->applyConfig(
      "output.session_start_volume_ceiling_percent", "45", error_))
      << error_;
  const renderer_pb::ConfigSection updated = output();
  EXPECT_EQ(field(updated, "output.session_start_volume_ceiling_percent")
                ->value(),
            "45");
  EXPECT_EQ(loadSettingsOverrides().at(
                "output.session_start_volume_ceiling_percent"),
            "45");

  std::string sessionError;
  ASSERT_TRUE(player_->beginSessionVolume({}, sessionError)) << sessionError;
  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.volume().current(), 45u);
  player_->endSessionVolume();
}

TEST_F(NativePlayerSettingsTest, DirectSessionCapsALouderVolumeAtTheCeiling) {
  std::string error;
  ASSERT_TRUE(player_->beginSessionVolume({}, error)) << error;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_TRUE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 30u);
  player_->endSessionVolume();
}

TEST_F(NativePlayerSettingsTest, DirectSessionDoesNotRaiseAQuieterVolume) {
  player_->setVolume(20);
  std::string error;
  ASSERT_TRUE(player_->beginSessionVolume({}, error)) << error;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_EQ(snapshot.volume().current(), 20u);
  player_->endSessionVolume();
}

TEST_F(NativePlayerSettingsTest,
       FixedOutputSessionRestoresTheRendererModeAndVolume) {
  player_->setVolume(20);
  std::string error;
  ASSERT_TRUE(player_->beginSessionVolume(SessionVolumePolicy{true}, error))
      << error;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_FALSE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 100u);

  player_->endSessionVolume();
  player_->fillSnapshot(snapshot);
  EXPECT_TRUE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 20u);
}

TEST_F(NativePlayerSettingsTest, AModeChangedMidFixedSessionAppliesWhenItEnds) {
  player_->setVolume(20);
  std::string error;
  ASSERT_TRUE(player_->beginSessionVolume(SessionVolumePolicy{true}, error))
      << error;

  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "fixed", error_))
      << error_;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_FALSE(snapshot.volume().supported())
      << "the session override stays in force until the session ends";

  player_->endSessionVolume();
  player_->fillSnapshot(snapshot);
  // The mid-session choice is live, and the pre-session 20% was not pushed
  // onto it.
  EXPECT_FALSE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 100u);
  EXPECT_EQ(field(output(), "output.volume_mode")->value(), "fixed");
}

TEST_F(NativePlayerSettingsTest, PersistentlyFixedOutputIsAcceptedAtUnity) {
  ASSERT_TRUE(player_->applyConfig("output.volume_mode", "fixed", error_))
      << error_;
  std::string error;
  ASSERT_TRUE(player_->beginSessionVolume({}, error)) << error;

  renderer_pb::StateSnapshot snapshot;
  player_->fillSnapshot(snapshot);
  EXPECT_FALSE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 100u);

  player_->setVolume(10);
  player_->fillSnapshot(snapshot);
  EXPECT_FALSE(snapshot.volume().supported());
  EXPECT_EQ(snapshot.volume().current(), 100u);
  player_->endSessionVolume();
}

TEST_F(NativePlayerSettingsTest, AStoredCardMixerWithoutOneSaysWhatToChoose) {
  player_.reset();
  saveSettingsOverrides(
      {{"output.device", "null"}, {"output.volume_mode", "hardware"}});
  player_ = std::make_shared<NativePlayer>(ioc_);

  std::string error;
  EXPECT_FALSE(player_->beginSessionVolume({}, error));
  EXPECT_THAT(error, ::testing::HasSubstr("Automatic or Software"));
}

TEST_F(NativePlayerSettingsTest, AnUndeclaredPathIsRefused) {
  EXPECT_FALSE(player_->applyConfig("output.nonsense", "1", error_));
  EXPECT_EQ(error_, "unknown setting");
}

TEST_F(NativePlayerSettingsTest,
       DormantLegacyManualPreampStaysOffUntilEnabled) {
  player_.reset();
  saveSettingsOverrides({{"output.device", "null"},
                         {"dsp.preamp", "manual"},
                         {"dsp.preamp_db", "-4"}});
  player_ = std::make_shared<NativePlayer>(ioc_);
  EXPECT_EQ(field(roomCorrection(), "dsp.preamp_enabled")->value(), "false");
  ASSERT_TRUE(player_->dspSettings()->applyConfig("dsp.preamp_enabled", "true",
                                                  error_));
  player_.reset();
  player_ = std::make_shared<NativePlayer>(ioc_);
  const auto restored = roomCorrection();
  EXPECT_EQ(field(restored, "dsp.enabled")->value(), "false");
  EXPECT_EQ(field(restored, "dsp.preamp_enabled")->value(), "true");
  EXPECT_EQ(field(restored, "dsp.preamp_db")->value(), "-4");
}

TEST_F(NativePlayerSettingsTest, ManualHeadroomAcceptsSignedGainAndRestoresIt) {
  const auto config = roomCorrection();
  const auto *gain = field(config, "dsp.preamp_db");
  ASSERT_NE(gain, nullptr);
  EXPECT_EQ(gain->decimal_range().min(), -30);
  EXPECT_EQ(gain->decimal_range().max(), 30);
  DspSettings settings([] {});
  ASSERT_TRUE(settings.applyConfig("dsp.preamp", "manual", error_));
  for (const auto value : {"-30", "0", "0.1", "+30"}) {
    ASSERT_TRUE(settings.applyConfig("dsp.preamp_db", value, error_)) << error_;
    EXPECT_EQ(settings.current().preampDb, std::stod(value));
  }
  DspSettings restored([] {});
  EXPECT_EQ(restored.current().preampDb, 30.);
}

TEST_F(NativePlayerSettingsTest, RetiredExpansionSettingPreservesRoomEqOnUpgrade) {
  player_.reset();
  saveSettingsOverrides({{"output.device", "null"},
                         {"spatial.expansion", "strong"},
                         {"dsp.preamp_db", "-3.5"}});
  player_ = std::make_shared<NativePlayer>(ioc_);

  renderer_pb::ConfigSection roomEq;
  player_->dspSettings()->fillConfig(roomEq);
  const auto *preamp = field(roomEq, "dsp.preamp_db");
  ASSERT_NE(preamp, nullptr);
  EXPECT_EQ(preamp->value(), "-3.5");
  EXPECT_FALSE(player_->applyConfig("spatial.expansion", "strong", error_));
  EXPECT_EQ(error_, "unknown setting");
}

TEST_F(NativePlayerSettingsTest,
       VerifiedRewProfileSurvivesRestartAndFailedReplacement) {
  const std::string id =
      "02e63d4683c20e8abb80f837820945dd75c0f5063778841e759cdee4c5005d14";
  renderer_pb::DspProfile profile;
  profile.set_version(1);
  profile.set_name("Stereo room");
  auto &band = *profile.add_shared();
  band.set_type(renderer_pb::DspProfile::Band::PEAK);
  band.set_frequency_hz(1000);
  band.set_gain_db(-6);
  band.set_q(2);
  LocalHttpServer server(std::map<std::string, std::string, std::less<>>{
      {"/room", profile.SerializeAsString()}});
  auto downloads = std::make_shared<ProfileDownloads>(ioc_);
  auto apply = [&](std::string hash, std::string url) {
    ConfigService config({player_->dspSettings()});
    renderer_pb::ConfigUpdate update;
    update.set_dsp_profile_url(url);
    auto setting = update.add_settings();
    setting->set_path("dsp.profile");
    setting->set_value(hash);
    renderer_pb::ConfigResult result;
    const bool accepted = downloads->prepare(
        update, [&](const auto &verified, const auto &error) {
          config.apply(update, result, verified, error);
        });
    EXPECT_TRUE(accepted);
    if (accepted) {
      ioc_.restart();
      while (result.outcomes().empty() && ioc_.run_one()) {
      }
    }
    EXPECT_EQ(result.outcomes_size(), 1);
    return result.outcomes().empty() ? renderer_pb::ConfigResult::Outcome{}
                                     : result.outcomes(0);
  };
  EXPECT_TRUE(apply(id, server.url("/room")).applied());
  EXPECT_FALSE(apply(std::string(64, 'a'), server.url("/room")).applied());
  EXPECT_EQ(loadSettingsOverrides().at("dsp.profile"), id);
  player_ = std::make_shared<NativePlayer>(ioc_);
  renderer_pb::ConfigSection out;
  player_->dspSettings()->fillConfig(out);
  EXPECT_EQ(field(out, "dsp.profile")->options(1).label(), "Stereo room");
  EXPECT_TRUE(apply(id, "").applied());
  ConfigService config({player_->dspSettings()});
  renderer_pb::ConfigSnapshot old;
  config.fillSnapshot(old, false);
  EXPECT_EQ(field(old.sections(0), "dsp.preamp_db")->type(),
            renderer_pb::CONFIG_FIELD_TYPE_STRING);
  EXPECT_TRUE(
      player_->dspSettings()->applyConfig("dsp.preamp_db", "-3.5", error_));
  for (const std::string invalid : {"nan", "-inf", "-30.1", "30.1", "+-2", "++3", "-3.5x"})
    EXPECT_FALSE(
        player_->dspSettings()->applyConfig("dsp.preamp_db", invalid, error_));
}

TEST(ProfileDownloadsTest, DuplicateSelectionsAreRefusedBeforeFetch) {
  boost::asio::io_context io;
  auto downloads = std::make_shared<ProfileDownloads>(io);
  renderer_pb::ConfigUpdate update;
  for (const auto *value : {"first", "second"}) {
    auto *setting = update.add_settings();
    setting->set_path("dsp.profile");
    setting->set_value(value);
  }
  std::string refusal;
  EXPECT_TRUE(downloads->prepare(
      update, [&](const auto &, const auto &error) { refusal = error; }));
  EXPECT_EQ(refusal, "Select one DSP profile per update");
}

TEST(ProfileDownloadsTest, ShutdownDropsOutstandingReplies) {
  boost::asio::io_context io;
  auto downloads = std::make_shared<ProfileDownloads>(io);
  renderer_pb::ConfigUpdate update;
  auto *setting = update.add_settings();
  setting->set_path("dsp.profile");
  setting->set_value("invalid-hash");
  bool replied = false;
  EXPECT_TRUE(downloads->prepare(
      update, [&](const auto &, const auto &) { replied = true; }));
  downloads.reset();
  io.run();
  EXPECT_FALSE(replied);
}

} // namespace
