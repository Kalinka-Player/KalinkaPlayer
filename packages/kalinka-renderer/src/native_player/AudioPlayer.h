#ifndef AUDIO_PLAYER_H
#define AUDIO_PLAYER_H

#include <list>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include "AlsaAudioEmitter.h"
#include "AlsaVolumeControl.h"
#include "Config.h"
#include "PlaybackEvents.h"
#include "SignalPath.h"
#include "dsp/output/SpeakerMap.h"

struct StreamState;
class AudioStreamSwitcher;
class LiveFir;
class FirFilterBank;
class DspStage;
namespace peq {
struct Settings;
}
class OutputStage;
struct StreamNodes;
class StateMonitor;

enum AudioFormat {
  FormatFlac = 0,
  FormatMpeg,
  FormatVorbis,
  FormatUnsupported,
  FormatDsd,
  FormatWav,
  FormatDash,
  FormatMp4,
  FormatAdts,
  FormatLivePcm,
  FormatMusepack
};

using StreamId = size_t;

class AudioPlayer {
public:
  AudioPlayer(const Config &config, std::shared_ptr<LiveFir> fir = nullptr,
              std::vector<unsigned> firRates = {});
  ~AudioPlayer();

  // Append a stream under a caller-assigned id (the play queue owns id
  // allocation; ids must be unique among live streams). Playback starts
  // automatically if no non-finished stream is currently active (e.g. after
  // stop() or clearAll()). startOffsetMs begins the stream partway in, so no
  // seek follows the append.
  void append(StreamId id, const std::string &url,
              const AudioFormat format = AudioFormat::FormatFlac,
              size_t startOffsetMs = 0,
              std::optional<FrameRange> range = std::nullopt);

  // Remove a stream from the playback queue by StreamId.
  void remove(StreamId id);

  // Remove all streams from the queue but keep the stream switcher connected
  // to the emitter. Unlike stop(), the audio device stays open and playback
  // resumes automatically when a new stream is appended.
  void clearAll();

  // Stop playback and close the device.
  void stop();

  // Pause the playback.
  // Note that if paused for too long, the http stream may be closed by the
  // server. The API supports reconnection but depending on the URL, it might
  // expire by the time the player tries to reconnect.
  void pause();

  // Resume the playback after pause().
  void resume();

  size_t seek(size_t positionMs);

  // Retrieves the current state of the node (non-blocking)
  StreamState getState();

  // Returns all state changes one by one as they occur.
  // Waits for the state change if no new state has been set yet.
  std::unique_ptr<StateMonitor> monitor();

  // (Re)configure volume handling for the currently selected ALSA output.
  // `mode` is auto/hardware/software/fixed; `mixerControl` overrides the mixer
  // element (empty = auto-detect). Called when the local output device is set
  // up so its settings drive the native player; can be called again to change
  // mode at runtime. Until configured, the player is in "fixed" (no volume
  // control, bit-perfect) mode.
  /// Select a volume mode and put every inactive gain stage at unity. Returns
  /// false when a detected ALSA mixer cannot be set as the mode requires.
  /// @note With KALINKA_LEAVE_MIXER=1, software and fixed modes leave the
  /// mixer where it is: fixed output is then bit-perfect, and lets DSD out,
  /// only if the mixer already stands at 100 %.
  bool configureVolume(const std::string &mode, const std::string &mixerControl,
                       std::string *error = nullptr);

  // Volume control for the currently selected ALSA output. Values are 0..100
  // percent. getVolume() reports supported=false when no backend applies (e.g.
  // fixed mode, or hardware mode on a card with no mixer).
  VolumeState getVolume();
  void setVolume(int percent);

  // Monitor external hardware-mixer changes so the UI can track a knob / amixer
  // / another app. Reports for as long as it is held, whatever the mode does to
  // the mixer behind it. Mirrors monitor() for stream state.
  std::unique_ptr<VolumeMonitor> volumeMonitor();

  /// Every step the samples of @p stream, which @p heard describes, are taken
  /// through, from its decoded format to @p device, the format the card was
  /// opened at: format changes, processing and the software volume.
  SignalPath signalPath(const StreamInfo &heard,
                        const std::optional<StreamAudioFormat> &device,
                        std::optional<StreamId> stream) const;

  /// What happens in playback, for one listener to take and report; shared,
  /// so it outlives the player for a listener still waiting on it.
  std::shared_ptr<PlaybackEvents> playbackEvents() const { return events; }

  /// The level of what plays, for one listener to switch on and take; shared,
  /// so it outlives the player for a listener still waiting on it.
  std::shared_ptr<LevelMeter> levelMeter() const { return meter; }

  /// Sets what DSD converted to PCM is raised by, as `dsd.gain_db`
  /// @p setting names it: what plays now ramps to it.
  /// @throws std::invalid_argument for a value the setting does not have.
  void setDsdGain(const std::string &setting);
  /// Applies room correction on the running graph.
  void setRoomEq(peq::Settings settings,
                 std::shared_ptr<const FirFilterBank> fir = {});

  const std::vector<StreamAudioFormat> &outputFormats() const {
    return deviceFormats;
  }

  const std::optional<std::vector<unsigned>> &outputChannelCounts() const {
    return channelCounts;
  }

  /// Whether @p key is read as each stream is appended (those under `input.`
  /// and `decoder.`), rather than once, when the output is built.
  static bool isStreamKey(const std::string &key);

  /// How a track of one format is fetched over HTTP.
  struct HttpBuffering {
    /// Bytes held between the network and the decoder.
    size_t buffer;
    /// Bytes asked for at a time; 0 asks for the rest of the stream at once.
    size_t request;
  };

  /// The buffering @p config gives a track of @p format. DSD has its own
  /// buffer and asks for half of it at a time: DSD512 carries 5.6 MB a second,
  /// fifteen requests a second at PCM's 384,000 bytes.
  static HttpBuffering httpBuffering(const Config &config, AudioFormat format);

  /**
   * @brief Change a stream key for every stream appended from now on.
   *
   * Streams already appended, the one playing among them, keep what they were
   * built with. Safe to call from any thread.
   *
   * @return false, changing nothing, when @p key is not a stream key: anything
   * else needs a new AudioPlayer.
   */
  bool setStreamConfig(const std::string &key, const std::string &value);

private:
  const Config config;
  std::mutex streamConfigMutex_;
  Config streamConfig;
  const std::optional<std::vector<unsigned>> channelCounts;
  const std::optional<SpeakerMap> speakerMap;
  std::shared_ptr<AlsaAudioEmitter> audioEmitter;
  std::shared_ptr<AudioStreamSwitcher> streamSwitcher;
  /// What the device was probed to take when the player started.
  const std::vector<StreamAudioFormat> deviceFormats;
  const std::shared_ptr<LiveFir> liveFir;
  std::shared_ptr<DspStage> dspStage;
  /// Where software volume is applied, between the stage and the emitter.
  std::shared_ptr<OutputStage> outputStage;
  const std::shared_ptr<PlaybackEvents> events =
      std::make_shared<PlaybackEvents>();
  const std::shared_ptr<LevelMeter> meter = std::make_shared<LevelMeter>();
  std::list<StreamNodes> streamNodesList;

  // Outlives every mixer handed to it, and is shared with whoever listens: the
  // one thing here a mode change does not replace, so it needs no guarding.
  const std::shared_ptr<VolumeEvents> volumeEvents =
      std::make_shared<VolumeEvents>();

  // Guards the volume fields below. The volume API is called off the playback
  // serial executor (so it stays responsive) and may be reconfigured at
  // runtime, so volumeMode/softwarePercent/volumeControl can be touched
  // concurrently — without this lock that is a data race / use-after-free.
  mutable std::mutex volumeMutex_;
  std::unique_ptr<AlsaVolumeControl> volumeControl;
  // Fixed until configureVolume() runs (i.e. until the local output device is
  // set up) — so by default the player does no volume processing.
  VolumeMode volumeMode = VolumeMode::Fixed;
  int softwarePercent = 100;

  // Requires volumeMutex_ held by the caller.
  VolumeBackend activeBackend() const;

  Config currentStreamConfig();

  void disconnectAllStreams();
  void cleanUpFinishedStreams();
};

#endif
