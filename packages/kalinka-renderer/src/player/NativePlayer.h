#pragma once

#include <boost/asio.hpp>

#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "../capabilities/CapabilityService.h"
#include "../config/DspSettings.h"
#include "../native_player/AudioPlayer.h"
#include "../native_player/CardFixups.h"
#include "../native_player/StateMonitor.h"
#include "Player.h"

struct FirFilterBank;

/**
 * @brief The real Player: the native audio graph behind the protocol seam.
 *
 * Wraps AudioPlayer — the same graph the server's play queue drives — and
 * adds the two things it deliberately does not have:
 *
 * - **Token vocabulary.** The graph names streams by StreamId, the protocol
 *   by the Core's opaque source_token. Which stream a state is about comes
 *   stamped on the state itself, never inferred from ordering.
 * - **A thread boundary.** Graph states arrive on blocking monitors; two pump
 *   threads post them onto the io_context, so everything protocol-facing
 *   stays single-threaded.
 *
 * Configuration: output driver, device (enumerated from ALSA), volume mode,
 * and the numbers the graph is built with — how far ahead of the card it
 * buffers, how much of a stream it holds in memory, how long it waits on a
 * stream that has stopped arriving. Changing how the card is driven rebuilds
 * the graph — APPLY_COST_INTERRUPTS_PLAYBACK — and anything that was playing is
 * gone, as declared. The rebuild reports one STOPPED, from the new graph, and
 * when a source was on air it says `interrupted`, so the Core can play it
 * again: the session and its volume policy carry on. A retired graph's reports
 * still on their way are dropped. What the graph reads per stream, the buffer
 * sizes and the stall timeout, reaches each stream appended after the change,
 * while those already appended, the playing one among them, keep theirs —
 * APPLY_COST_INSTANT. Overrides that differ from the defaults are persisted to
 * the state directory (see SettingsPersistence) and loaded on construction; a
 * stored knob value its field would refuse as a write is dropped with a
 * warning, and the default stays. An applied change updates memory and the
 * file in one step.
 *
 * The format-change wait and reopen default per output (see CardFixups): the
 * device is asked what it plays through each time the graph is built, so a new
 * device brings its own. Written by hand, they keep their value on every device
 * until the selected output's own default is written back; while the output
 * does not open, every value written counts as written by hand.
 *
 * The config plane's paths are the renderer's own; the keys the graph is built
 * with are the backend's, and stay behind them.
 *
 * Capabilities: DSD is taken while `output.dsd_mode` is anything but
 * "disabled"; the output a track meets can still refuse it.
 *
 * If the graph cannot be built (no ALSA), the renderer stays up: commands
 * that need audio answer with PLAYBACK_STATE_ERROR, exactly like a track
 * that failed, and the next device change retries.
 *
 * @note All Player methods on the io_context thread, per the contract.
 */
class NativePlayer : public Player,
                     public CapabilitySource,
                     public std::enable_shared_from_this<NativePlayer> {
public:
  /// What a PCM plays through, if it can be told.
  using OutputLookup =
      std::function<std::optional<AlsaOutput>(const std::string &pcm)>;

  /// @param outputs Tells what the configured device plays through; ALSA's
  /// own unless a test stands in.
  explicit NativePlayer(boost::asio::io_context &ioc,
                        OutputLookup outputs = outputBehind);
  ~NativePlayer() override;

  void setStateSink(StateSink sink) override;
  void setSource(const kalinka::renderer::v1::Source &source) override;
  void enqueueSource(const kalinka::renderer::v1::Source &source) override;
  void removeSource(const std::string &sourceToken) override;
  void clearQueue() override;
  void pause() override;
  void resume() override;
  void stop() override;
  void setVolume(uint32_t percent) override;
  bool beginSessionVolume(const SessionVolumePolicy &policy,
                          std::string &error) override;
  void endSessionVolume() override;
  /// @p callback runs once a session has set the volume mode, and once its end
  /// has put it back: what plays as DSD goes by it.
  void onSessionVolume(std::function<void()> callback);
  void seek(uint64_t positionMs) override;
  void meterLevels(bool on, bool spectrum) override;
  void fillConfig(kalinka::renderer::v1::ConfigSection &out) const override;
  bool applyConfig(const std::string &path, const std::string &value,
                   std::string &error) override;
  void fillSnapshot(kalinka::renderer::v1::StateSnapshot &out) const override;
  void
  fillCapabilities(kalinka::renderer::v1::Capabilities &out) const override;

  /// The ALSA PCM `output.device` is set to, whether or not it opens.
  std::string outputDevice() const;

  /**
   * @brief The buffering section, declared apart from the sink it feeds.
   *
   * Register it beside the player. The values are the player's, so what comes
   * back holds a share of the player and can be registered for as long as it
   * likes. Requires the player to be owned by a shared_ptr already.
   */
  std::shared_ptr<ConfigContributor> bufferSettings();

  /// The network section, which is held and registered as bufferSettings() is.
  std::shared_ptr<ConfigContributor> networkSettings();
  /// The DSD section, which is held and registered as bufferSettings() is.
  std::shared_ptr<ConfigContributor> dsdSettings();
  /// FIR convolution, parametric EQ and preamp controls.
  std::shared_ptr<ConfigContributor> dspSettings();

private:
  /// Contributes one section of knobs; writes land back on the player.
  class KnobSection;
  class RoomCorrectionSection;

  struct TrackedSource {
    kalinka::renderer::v1::Source source;
    StreamId streamId;
  };

  bool ensurePlayer();
  /// Tells what the configured device plays through and takes its fixups as
  /// the defaults.
  void chooseCardFixups();
  bool lacksSubwooferOutputs() const;
  void rebuildPlayer();
  void updateRoomCorrection();
  /// Whether the graph holds a source it is playing, preparing or paused on.
  bool onAir() const;
  void startPumps();
  void stopPumps();
  StreamId appendSource(const kalinka::renderer::v1::Source &source);
  void onStreamState(const StreamState &state);
  /// What is done to the audio @p state reports, when anything is.
  std::optional<SignalPath> signalPathOf(const StreamState &state) const;
  /// Reports what plays again, as a live setting changed what is done to it.
  void restatePlayback();
  /// Reports @p event, unless the source it concerns is no longer tracked;
  /// one about a source read ahead of the one heard waits until it is heard,
  /// as a Core takes events only for the source it was told plays.
  void emitEvent(const PlaybackEvent &event);
  /// Sends @p heard as Levels, one message per window length.
  void emitLevels(const std::vector<LevelWindow> &heard);
  void emit(kalinka::renderer::v1::Envelope &env);
  void emitVolume(const VolumeState &volume, bool external);
  void reportUnavailable(const char *command);

  /// The Source a stamped state is about, or nullptr when it names none.
  const kalinka::renderer::v1::Source *
  sourceFor(const std::optional<StreamId> &streamId) const;
  std::optional<std::string>
  tokenFor(const std::optional<StreamId> &streamId) const;
  std::optional<std::string> currentToken() const;
  /// Ids rise with append order, so becoming current retires earlier streams.
  void forgetSourcesBefore(StreamId streamId);

  /// The defaults no output decides.
  static const std::map<std::string, std::string> &defaultSettings();
  /// Every setting's default, the selected output's fixups among them.
  std::map<std::string, std::string> defaults() const;
  void persistOverrides() const;
  /// Whatever section declared the path, the values live here.
  bool applySetting(const std::string &path, const std::string &value,
                    std::string &error);
  /// The settings the graph is built with, under the keys it reads them by.
  Config graphConfig() const;
  /// What the graph should run: fixed for a downstream session, else configured.
  /// The volume mode in force: a session's fixed output, else the configured
  /// one as direct output allows it.
  std::string effectiveVolumeMode() const;
  /// Bring the volume down to the session-start ceiling; false, with why,
  /// when it cannot be held to it.
  bool limitStartVolume(const std::string &mode, std::string &error);
  /// Give a rebuilt graph, whose software volume starts at full, the level
  /// @p before it; under the ceiling when another stage sets the level now.
  void carryVolumeOver(const VolumeState &before);
  /// What @p configured means here: Automatic never falls back to software
  /// volume under direct output, but to Fixed output.
  std::string volumeModeFor(const std::string &configured) const;
  /// Whether nothing in the renderer may alter the samples.
  bool direct() const;
  void fillOutputLimits(kalinka::renderer::v1::ConfigSection &out) const;
  /// The PCM rates played without resampling, ascending. Empty when unknown.
  std::vector<unsigned> outputRates() const;
  bool applySessionVolume(const SessionVolumePolicy &policy,
                          std::string &error);
  /// Takes out of @p out what direct output forbids: software volume,
  /// conversion to PCM, and the DSD settings that only shape a conversion.
  static void restrictToDirect(kalinka::renderer::v1::ConfigSection &out);

  boost::asio::io_context &ioc_;
  StateSink sink_;
  std::unique_ptr<DspSettings> dsp_;
  std::shared_ptr<FirFilterBank> firFilter_;
  std::shared_ptr<LiveFir> liveFir_;
  const OutputLookup outputs_;
  CardFixups cardFixups_ = cardFixups(std::nullopt);
  /// The device cardFixups_ were chosen for.
  std::string fixupsDevice_;
  /// Whether that device opened to say what it plays through.
  bool outputOpened_ = false;
  bool playsToSoundServer_ = false;
  /// Settings an output decides that were written by hand.
  std::set<std::string> handSet_;
  std::map<std::string, std::string> settings_ = defaults();
  // Never merged into settings_: that is the configured value, which the
  // config plane reports and persistOverrides() writes.
  bool sessionForcedFixed_ = false;
  std::function<void()> onSessionVolume_ = [] {};
  std::optional<std::string> sessionRestoreMode_;
  std::optional<int> sessionRestoreVolume_;

  std::unique_ptr<AudioPlayer> player_;
  // shared_ptr: each pump thread keeps its monitor alive; stop() is what
  // unblocks the thread, from the io_context side.
  std::shared_ptr<StateMonitor> stateMonitor_;
  std::shared_ptr<VolumeMonitor> volumeMonitor_;
  std::thread statePump_;
  std::thread volumePump_;
  std::jthread eventPump_;
  std::jthread levelPump_;
  /// Whether the session asks for Levels; outlives a rebuilt graph.
  bool metering_ = false;
  bool spectrum_ = false;
  // A retired graph's queued posts name streams and a device that are gone.
  uint64_t graphGeneration_ = 0;
  // Carried across rebuilds until a STOPPED reports it.
  bool interruptPending_ = false;
  /// Whether the volume is software, and below full, as the last restated
  /// signal path showed it.
  std::optional<std::pair<bool, bool>> tracedVolume_;

  StreamId nextStreamId_ = 1;
  // Every stream the graph still knows about, in append (= switch) order.
  std::vector<TrackedSource> sources_;
  std::optional<StreamId> currentId_;
  // The latest of each kind about a stream not yet heard.
  std::vector<PlaybackEvent> unheardEvents_;
};
