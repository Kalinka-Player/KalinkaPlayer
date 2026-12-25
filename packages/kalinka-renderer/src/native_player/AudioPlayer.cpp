#include "AudioPlayer.h"
#include "AlsaAudioEmitter.h"
#include "AudioStreamSwitcher.h"
#include "Config.h"
#include "DsdFormat.h"
#include "Log.h"
#include "PerfMon.h"
#include "PlaybackPcm.h"
#include "StateMonitor.h"
#include "StreamNodes.h"
#include "dsp/DelayLine.h"
#include "dsp/DspStage.h"
#include "dsp/dsd/DsdFilterSetting.h"
#include "dsp/dsd/DsdGainSetting.h"
#include "dsp/dsd/DsdPcmRate.h"
#include "dsp/dsd/DsdToPcmProcessor.h"
#include "dsp/fir/LiveFir.h"
#include "dsp/output/OutputStage.h"

#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <expected>
#include <functional>
#include <string_view>
#include <vector>

namespace {

double dsdGain(const std::string &setting) {
  return std::pow(10.0, dsdGainDb(setting) / 20.0);
}

// Nothing in the graph may alter the samples: no conversion of DSD either.
bool directOutput(const Config &config) {
  return value_or(config, "output.direct", std::string("false")) == "true";
}

Config playbackConfig(Config config) {
  if (value_or(config, kSubwooferEnabled, false)) {
    auto &mode =
        config.try_emplace("output.dsd_mode", "disabled").first->second;
    if (directOutput(config) || mode == "native" || mode == "dop")
      throw std::invalid_argument("2.1 output requires PCM processing");
    if (mode == "auto")
      mode = "pcm";
  }
  return config;
}

// DSD in `pcm` mode, and in `auto` where it does not play natively, is
// converted in the stage, unless direct output forbids any conversion.
// `dsp.delay_ms` stands in for a filter's latency in tests.
std::unique_ptr<DspProcessor>
dspProcessorFor(const Config &config,
                const std::vector<StreamAudioFormat> &device,
                const std::shared_ptr<LiveFir> &fir) {
  const auto mode = value_or(config, "output.dsd_mode", std::string("disabled"));
  if (!directOutput(config) && (mode == "pcm" || mode == "auto")) {
    return std::make_unique<DsdToPcmProcessor>(
        device,
        dsdPcmMultiple(value_or(config, "dsd.pcm_rate", std::string("auto"))),
        dsdFilterSetting(value_or(config, "dsd.filter", std::string("auto"))),
        fir);
  }
  const auto delay =
      std::chrono::milliseconds(value_or(config, "dsp.delay_ms", 0));
  return delay.count() > 0 ? std::make_unique<DelayLine>(delay) : nullptr;
}

// On a desktop's own device, raising the mixer raises everything it plays.
bool mixerLeftAlone() {
  const char *value = std::getenv("KALINKA_LEAVE_MIXER");
  return value != nullptr && std::string_view(value) == "1";
}

bool isInvalidState(AudioGraphNodeState state) {
  return state == AudioGraphNodeState::FINISHED ||
         state == AudioGraphNodeState::STOPPED ||
         state == AudioGraphNodeState::ERROR;
}

// Map a 0..100 percent to a linear amplitude gain for software volume. Cubic
// gives a roughly perceptual taper (~ -18 dB at 50%) and lands exactly on 1.0
// at 100%, which the output stage passes untouched.
double percentToGain(int percent) {
  const double p = std::clamp(percent, 0, 100) / 100.0;
  return p * p * p;
}

/// @param nativeDsdAllowed Whether native DSD may play now, asked once a DSD
/// track's header is read.
DsdOutput dsdOutput(const Config &config,
                    const std::vector<StreamAudioFormat> &deviceFormats,
                    std::function<bool()> nativeDsdAllowed) {
  const auto mode =
      value_or(config, "output.dsd_mode", std::string("disabled"));
  if (mode == "disabled")
    return std::unexpected(DSD_DISABLED_ERROR);
  // PCM is refused from the formats the converter picks its rate from.
  return [device = value_or(config, "output.alsa.device",
                            std::string("default")),
          mode, nativeDsdAllowed = std::move(nativeDsdAllowed),
          direct = directOutput(config),
          deviceFormats](unsigned rate, unsigned channels) {
    if (direct && mode != "native" && mode != "dop")
      return chooseDirectDsdOutput(probeOutput(device), nativeDsdAllowed(),
                                   rate, channels);
    if (mode == "pcm")
      return chooseDsdOutput({.formats = deviceFormats}, mode, rate, channels);
    if (mode == "auto") {
      const bool allowed = nativeDsdAllowed();
      return chooseAutomaticDsdOutput(
          allowed ? probeOutput(device) : OutputCapabilities{}, deviceFormats,
          allowed, rate, channels);
    }
    return chooseDsdOutput(probeOutput(device), mode, rate, channels);
  };
}

} // namespace

AudioPlayer::AudioPlayer(const Config &settings, std::shared_ptr<LiveFir> fir,
                         std::vector<unsigned> firRates)
    : config(playbackConfig(settings)), streamConfig(config),
      channelCounts(probePcmChannelCounts(
          value_or(config, "output.alsa.device", std::string("default")))),
      speakerMap([&]() -> std::optional<SpeakerMap> {
        if (directOutput(config))
          return std::nullopt;
        const auto map = SpeakerMap::parse(
            value_or(config, kSubwooferMap, std::string(kDefaultSpeakerMap)));
        const bool enabled = value_or(config, kSubwooferEnabled, false);
        auto routing = map.forOutput(enabled, channelCounts);
        if (!enabled && routing.channels == 2 && routing.destinations[0] == 0)
          return std::nullopt;
        return routing;
      }()),
      audioEmitter(std::make_shared<AlsaAudioEmitter>(config, speakerMap)),
      streamSwitcher(std::make_shared<AudioStreamSwitcher>()),
      // Before PCM holds the device; queued DSD tracks choose from the cache.
      device(probeOutput(
          value_or(config, "output.alsa.device", std::string("default")),
          speakerMap ? speakerMap->channels : kPcmDeviceChannels)),
      liveFir(std::move(fir)),
      dspStage(std::make_shared<DspStage>(
          liveFir, dspProcessorFor(config, device.formats, liveFir))),
      outputStage(std::make_shared<OutputStage>(
          device.formats, std::random_device{}(), std::move(firRates),
          speakerMap,
          value_or(config, kSubwooferCutoff, kDefaultCrossoverHz))) {
  dspStage->connectTo(streamSwitcher);
  outputStage->connectTo(dspStage);
  outputStage->reportTo(
      events,
      [stage = dspStage]() { return stage->unsettledFramesInLastRead(); },
      liveFir ? std::function<bool()>([fir = liveFir] { return fir->passesThrough(); })
              : std::function<bool()>());
  setDsdGain(value_or(config, "dsd.gain_db", std::string("safe")));
  audioEmitter->fadeWith(outputStage);
  outputStage->meterTo(meter);
  audioEmitter->meterWith(meter);
  std::erase_if(streamConfig,
                [](const auto &entry) { return !isStreamKey(entry.first); });
  // Renderer delta: no initLogger() — the renderer owns the spdlog setup.
  perfmon_print_periodically(5);
  // Volume handling stays "fixed" (no processing) until the local output device
  // is set up and calls configureVolume(). Volume settings now live on that
  // device's module config, not in the global config read here.
}

bool AudioPlayer::configureVolume(const std::string &mode,
                                  const std::string &mixerControl,
                                  std::string *error) {
  std::lock_guard<std::mutex> lock(volumeMutex_);
  const VolumeMode requested = parseVolumeMode(mode);
  auto mixer = std::make_unique<AlsaVolumeControl>(
      value_or(config, "output.alsa.device", std::string("default")),
      mixerControl,
      [events = volumeEvents](int percent) { events->publish(percent); });

  // Software attenuation and fixed output both require the card-side stage at
  // unity. Without this, software mode attenuates twice and fixed does not mean
  // bit-perfect output when an ALSA mixer was previously left below 100%.
  const bool needsUnity =
      requested == VolumeMode::Software || requested == VolumeMode::Fixed;
  if (needsUnity && mixer->available()) {
    if (mixerLeftAlone()) {
      spdlog::info("KALINKA_LEAVE_MIXER is set: the ALSA mixer stays at {}%",
                   mixer->getVolume());
    } else if (!mixer->setVolume(100) || mixer->getVolume() != 100) {
      if (error != nullptr) {
        *error = "ALSA mixer could not be set to 100%";
      }
      return false;
    }
  }

  const auto mixerPercent = mixer->available()
                                ? std::optional<int>(mixer->getVolume())
                                : std::nullopt;
  if (requested == VolumeMode::Fixed && !allowsDsd(requested, mixerPercent)) {
    spdlog::warn("Fixed output with the ALSA mixer at {}%: DSD stays off",
                 mixerPercent.value_or(-1));
  }
  volumeMode = requested;
  audioEmitter->setDsdAllowed(allowsDsd(requested, mixerPercent));
  // Only an active hardware backend needs to stay open and report external
  // changes. Software/fixed used the mixer above solely to establish unity.
  volumeControl =
      (requested == VolumeMode::Hardware || requested == VolumeMode::Auto)
          ? std::move(mixer)
          : nullptr;
  // Keep the output's gain consistent with the active backend so a mode
  // switch (or Auto resolving to hardware) can't leave stale attenuation
  // behind: only the software backend applies gain; everything else must stay
  // bit-perfect (unity).
  outputStage->setGain(activeBackend() == VolumeBackend::Software
                           ? percentToGain(softwarePercent)
                           : 1.0);
  spdlog::info("AudioPlayer volume configured: mode={}, hardware mixer {}", mode,
               (volumeControl && volumeControl->available()) ? "available"
                                                             : "unavailable");
  return true;
}

AudioPlayer::~AudioPlayer() { stop(); }

void AudioPlayer::append(StreamId id, const std::string &url,
                         const AudioFormat format, size_t startOffsetMs,
                         std::optional<FrameRange> range) {
  cleanUpFinishedStreams();
  if (std::any_of(streamNodesList.begin(), streamNodesList.end(),
                  [id](const StreamNodes &s) { return s.id == id; })) {
    spdlog::warn("Stream id={} already queued; appending anyway", id);
  }
  spdlog::debug("Appending stream id={} startOffset={}ms", id, startOffsetMs);
  const auto current = currentStreamConfig();
  StreamNodes newStream(
      id, url, current,
      dsdOutput(current, device.formats,
                [emitter = std::weak_ptr<const AlsaAudioEmitter>(audioEmitter)] {
                  const auto alive = emitter.lock();
                  return alive && alive->dsdIsAllowed();
                }),
      format, startOffsetMs, range, fileOrHttpInput(current));
  streamSwitcher->connectTo(newStream.output());
  audioEmitter->connectTo(outputStage);
  streamNodesList.emplace_back(std::move(newStream));
}

void AudioPlayer::remove(StreamId id) {
  auto stream = std::find_if(streamNodesList.begin(), streamNodesList.end(),
                             [id](const StreamNodes &s) { return s.id == id; });
  if (stream != streamNodesList.end()) {
    audioEmitter->cut(id);
    outputStage->discardRoomEq(id);
    streamSwitcher->disconnect(stream->output());
    dspStage->discard(id);
    streamNodesList.erase(stream);
  } else {
    spdlog::warn("Stream id={} not found", id);
  }
}

void AudioPlayer::clearAll() {
  disconnectAllStreams();
  dspStage->discardAll();
  outputStage->discardRoomEq();
}

void AudioPlayer::stop() {
  audioEmitter->disconnect(outputStage);
  disconnectAllStreams();
  dspStage->discardAll();
  outputStage->discardRoomEq();
}

void AudioPlayer::pause() { audioEmitter->pause(true); }
void AudioPlayer::resume() { audioEmitter->pause(false); }

size_t AudioPlayer::seek(size_t positionMs) {
  return audioEmitter->seek(positionMs);
}

StreamState AudioPlayer::getState() { return audioEmitter->getState(); }

std::unique_ptr<StateMonitor> AudioPlayer::monitor() {
  return std::make_unique<StateMonitor>(audioEmitter.get());
}

VolumeBackend AudioPlayer::activeBackend() const {
  switch (volumeMode) {
  case VolumeMode::Hardware:
    return (volumeControl && volumeControl->available())
               ? VolumeBackend::Hardware
               : VolumeBackend::None;
  case VolumeMode::Software:
    return VolumeBackend::Software;
  case VolumeMode::Fixed:
    return VolumeBackend::None;
  case VolumeMode::Auto:
  default:
    return (volumeControl && volumeControl->available())
               ? VolumeBackend::Hardware
               : VolumeBackend::Software;
  }
}

VolumeState AudioPlayer::getVolume() {
  std::lock_guard<std::mutex> lock(volumeMutex_);
  VolumeState state;
  state.max = 100;
  switch (volumeMode) {
  case VolumeMode::Auto:
    state.controlMode = "auto";
    break;
  case VolumeMode::Hardware:
    state.controlMode = "hardware";
    break;
  case VolumeMode::Software:
    state.controlMode = "software";
    break;
  case VolumeMode::Fixed:
    state.controlMode = "fixed";
    break;
  }
  switch (activeBackend()) {
  case VolumeBackend::Hardware: {
    const int v = volumeControl->getVolume();
    state.supported = v >= 0;
    state.current = v >= 0 ? v : 0;
    state.backend = static_cast<int>(VolumeBackend::Hardware);
    state.dbValues = volumeControl->dbValues();
    break;
  }
  case VolumeBackend::Software:
    state.supported = true;
    state.current = softwarePercent;
    state.backend = static_cast<int>(VolumeBackend::Software);
    state.dbValues = cubicVolumeDb();
    break;
  case VolumeBackend::None:
  default:
    state.supported = false;
    state.current = volumeMode == VolumeMode::Fixed ? 100 : 0;
    state.backend = static_cast<int>(VolumeBackend::None);
    break;
  }
  return state;
}

void AudioPlayer::setVolume(int percent) {
  std::lock_guard<std::mutex> lock(volumeMutex_);
  percent = std::clamp(percent, 0, 100);
  switch (activeBackend()) {
  case VolumeBackend::Hardware:
    volumeControl->setVolume(percent);
    break;
  case VolumeBackend::Software:
    softwarePercent = percent;
    outputStage->setGain(percentToGain(percent));
    break;
  case VolumeBackend::None:
  default:
    spdlog::debug("setVolume({}) ignored: no active volume backend "
                  "(mode=fixed or no hardware mixer)",
                  percent);
    break;
  }
}

std::unique_ptr<VolumeMonitor> AudioPlayer::volumeMonitor() {
  // No lock and no backend to ask: the monitor listens to the player, not to
  // whichever mixer happens to be open, so a later mode change reaches it too.
  return std::make_unique<VolumeMonitor>(volumeEvents);
}

SignalPath AudioPlayer::signalPath(
    const StreamInfo &heard, const std::optional<StreamAudioFormat> &device,
    std::optional<StreamId> stream) const {
  const auto decoded = heard.decodedFormat.value_or(heard.format);
  const auto source = dspStage->handsOn(decoded);
  const bool firDry = liveFir && liveFir->handles(decoded) &&
                      !liveFir->filtering(decoded);
  SignalPath path;
  if (!isDsd(decoded.sampleFormat) && isFloat(source.sampleFormat) &&
      source.sampleFormat != decoded.sampleFormat)
    path.steps.push_back(signal_step::toFloat(
        decoded, firDry ? "ready for room correction" : ""));
  const auto processed = dspStage->describe(decoded);
  path.steps.insert(path.steps.end(), processed.steps.begin(),
                    processed.steps.end());
  path.latencyMs = processed.latencyMs;
  bool softwareVolume;
  {
    std::lock_guard lock(volumeMutex_);
    softwareVolume = activeBackend() == VolumeBackend::Software;
  }
  const auto added = outputStage->describe(decoded, source, heard.format,
                                           firDry, softwareVolume, stream);
  path.steps.insert(path.steps.end(), added.begin(), added.end());
  if (device)
    if (const auto moved = signal_step::container(heard.format, *device))
      path.steps.push_back(*moved);
  return path;
}

void AudioPlayer::setRoomEq(peq::Settings settings,
                            std::shared_ptr<const FirFilterBank> fir) {
  outputStage->setRoomEq(std::move(settings), std::move(fir));
}

void AudioPlayer::setDsdGain(const std::string &setting) {
  outputStage->setDsdGain(dsdGain(setting));
}

bool AudioPlayer::isStreamKey(const std::string &key) {
  return key.starts_with("input.") || key.starts_with("decoder.");
}

bool AudioPlayer::setStreamConfig(const std::string &key,
                                  const std::string &value) {
  if (!isStreamKey(key)) {
    return false;
  }
  std::lock_guard<std::mutex> lock(streamConfigMutex_);
  streamConfig.insert_or_assign(key, value);
  return true;
}

void AudioPlayer::probeUnknownOutput() {
  if (device.access == DeviceAccess::Unknown)
    device = probeOutput(
        value_or(config, "output.alsa.device", std::string("default")),
        speakerMap ? speakerMap->channels : kPcmDeviceChannels);
}

std::vector<unsigned> AudioPlayer::dsdRates() const {
  if (!audioEmitter->dsdIsAllowed())
    return {};
  return ::dsdRates(
      device, value_or(config, "output.dsd_mode", std::string("disabled")));
}

Config AudioPlayer::currentStreamConfig() {
  std::lock_guard<std::mutex> lock(streamConfigMutex_);
  auto result = streamConfig;
  // Immutable output settings are needed by DSD's transport packer. They do
  // not become live stream knobs: changing any still rebuilds the graph.
  result["output.alsa.device"] =
      value_or(config, "output.alsa.device", std::string("default"));
  result["output.dsd_mode"] =
      value_or(config, "output.dsd_mode", std::string("disabled"));
  result["output.direct"] =
      value_or(config, "output.direct", std::string("false"));
  return result;
}

void AudioPlayer::disconnectAllStreams() {
  for (auto &streamNodes : streamNodesList) {
    audioEmitter->cut(streamNodes.id);
    streamSwitcher->disconnect(streamNodes.output());
  }
  streamNodesList.clear();
}

void AudioPlayer::cleanUpFinishedStreams() {
  // A finished stream may still be heard, and seeking it must work until then.
  const auto heard = audioEmitter->getState().streamId;
  bool reachedHeard = false;
  for (auto it = streamNodesList.begin(); it != streamNodesList.end();) {
    reachedHeard = reachedHeard || it->id == heard;
    const auto state = it->output()->getState().state;
    if (isInvalidState(state) &&
        !(reachedHeard && state == AudioGraphNodeState::FINISHED)) {
      // Keep switcher state in sync: removing the stream from our bookkeeping
      // alone is not enough, it must be disconnected from the switcher too.
      streamSwitcher->disconnect(it->output());
      it = streamNodesList.erase(it);
    } else {
      ++it;
    }
  }
}
