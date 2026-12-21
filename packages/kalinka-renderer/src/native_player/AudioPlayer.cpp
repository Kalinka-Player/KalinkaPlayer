#include "AudioPlayer.h"
#include "AdtsStreamDecoder.h"
#include "AlsaAudioEmitter.h"
#include "AudioGraphHttpStream.h"
#include "AudioStreamSwitcher.h"
#include "Config.h"
#include "ContainerStreamDecoder.h"
#include "DashStreamDecoder.h"
#include "DsdContainer.h"
#include "DsdFormat.h"
#include "FileInputNode.h"
#include "FlacStreamDecoder.h"
#include "LivePcmStreamDecoder.h"
#include "Log.h"
#include "Mp3StreamDecoder.h"
#include "Mp4StreamDecoder.h"
#include "MusepackStreamDecoder.h"
#include "PerfMon.h"
#include "PlaybackPcm.h"
#include "SineWaveNode.h"
#include "StateMonitor.h"
#include "VorbisStreamDecoder.h"
#include "WavContainer.h"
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
#include <span>
#include <string_view>
#include <vector>

namespace {
// These numbers can be reduced depending on audio bitness,
// sample rate and network throughput.
//
// 1.5MB = 1s for 192KHz / 24bit audio / stereo
const size_t FLAC_BUFFER_SIZE = 1536000;
const size_t MPEG_BUFFER_SIZE = 768000;
const size_t VORBIS_BUFFER_SIZE = 768000;
// Decoded to float: twice the bytes of 16-bit audio.
const size_t MUSEPACK_BUFFER_SIZE = 1536000;
const size_t WAV_BUFFER_SIZE = 1536000;
const size_t DSD_BUFFER_SIZE = 1536000;
// 0.7 s of DSD512, 6 s of DSD64.
const size_t DSD_HTTP_BUFFER_SIZE = 4096000;
// MP4 may carry hi-res FLAC or ALAC as well as AAC.
const size_t AAC_BUFFER_SIZE = 1536000;
// 750KB, 50% of flac buffer size
// approx. flac compression ratio is 50%
const size_t HTTP_BUFFER_SIZE = 768000;

const size_t CHUNK_SIZE = HTTP_BUFFER_SIZE / 2;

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

/**
 * @brief Stands in for a source this player cannot play.
 *
 * Reports @p reason as a decoder error under its own stream id and yields no
 * data, so a queued source fails only once it becomes current, as a decoder
 * error would. The source itself is never opened.
 */
class UnsupportedStreamNode : public AudioGraphOutputNode {
public:
  UnsupportedStreamNode(StreamId id, std::string reason) : AudioGraphNode(id) {
    setState({AudioGraphNodeState::ERROR,
              {StreamErrorSource::DECODER, std::move(reason)}});
  }

  size_t read(void *, size_t) override { return 0; }
  size_t waitForData(std::stop_token, size_t) override { return 0; }
  size_t waitForDataFor(std::stop_token, std::chrono::milliseconds,
                       size_t) override {
    return 0;
  }
};

// Pseudo-scheme for the speaker test:
//   tone://<left|right|both>?freq=<hz>&duration_ms=<ms>
// Generates audio in-process (SineWaveNode) instead of reading a stream, so
// no decoder is attached. Out-of-range values are clamped, unknown channel
// names fall back to both.
struct ToneSpec {
  int frequency = 440;
  int durationMs = 2000;
  ToneChannel channel = ToneChannel::Both;
};

ToneSpec parseToneUrl(const std::string &url) {
  ToneSpec spec;
  std::string rest = url.substr(7); // strip "tone://"
  std::string query;
  const auto qpos = rest.find('?');
  if (qpos != std::string::npos) {
    query = rest.substr(qpos + 1);
    rest = rest.substr(0, qpos);
  }
  if (rest == "left") {
    spec.channel = ToneChannel::Left;
  } else if (rest == "right") {
    spec.channel = ToneChannel::Right;
  }

  size_t start = 0;
  while (start < query.size()) {
    auto end = query.find('&', start);
    if (end == std::string::npos) {
      end = query.size();
    }
    const auto kv = query.substr(start, end - start);
    const auto eq = kv.find('=');
    if (eq != std::string::npos) {
      const auto key = kv.substr(0, eq);
      const int value = std::atoi(kv.substr(eq + 1).c_str());
      if (key == "freq") {
        spec.frequency = value;
      } else if (key == "duration_ms") {
        spec.durationMs = value;
      }
    }
    start = end + 1;
  }

  spec.frequency = std::clamp(spec.frequency, 20, 20000);
  spec.durationMs = std::clamp(spec.durationMs, 100, 10000);
  return spec;
}
} // namespace

struct StreamNodes {
  using NodeChain = std::list<std::shared_ptr<AudioGraphOutputNode>>;
  NodeChain nodeChain;
  const std::string url;
  const StreamId id;

  /// @param nativeDsdAllowed Whether native DSD may play now, asked once a
  /// DSD track's header is read.
  StreamNodes(StreamId id, const std::string &url, const Config &config,
              std::span<const StreamAudioFormat> deviceFormats,
              std::function<bool()> nativeDsdAllowed, const AudioFormat format,
              size_t startOffsetMs, std::optional<FrameRange> range)
      : url(url), id(id) {
    if (range && ((format != AudioFormat::FormatFlac &&
                   format != AudioFormat::FormatWav) ||
                  url.starts_with("tone://"))) {
      nodeChain.emplace_back(std::make_shared<UnsupportedStreamNode>(
          id, "Unsupported format for a track frame range"));
      return;
    }
    if (url.substr(0, 7) == "tone://") {
      // Speaker-test tone, generated in-process — emits PCM frames directly,
      // so no decoder is attached and `format` is ignored.
      const auto spec = parseToneUrl(url);
      spdlog::debug("Creating SineWaveNode: freq={}Hz duration={}ms channel={}",
                    spec.frequency, spec.durationMs,
                    static_cast<int>(spec.channel));
      nodeChain.emplace_back(std::make_shared<SineWaveNode>(
          id, spec.frequency, spec.durationMs, 48000u, 16u, spec.channel));
      return;
    }

    if (format == AudioFormat::FormatDash) {
      nodeChain.emplace_back(std::make_shared<DashStreamDecoder>(
          id, url, value_or(config, "decoder.flac.buffer_size", FLAC_BUFFER_SIZE),
          startOffsetMs,
          std::chrono::seconds(value_or(
              config, "input.http.stall_timeout",
              AudioGraphHttpStream::DEFAULT_STALL_TIMEOUT.count())),
          value_or(config, "input.http.max_redirects",
                   AudioGraphHttpStream::DEFAULT_MAX_REDIRECTS)));
      return;
    }

    const auto decoder = decoderFor(config, deviceFormats,
                                    std::move(nativeDsdAllowed), format,
                                    startOffsetMs);
    if (!decoder) {
      nodeChain.emplace_back(
          std::make_shared<UnsupportedStreamNode>(id, decoder.error()));
      return;
    }

    if (url.substr(0, 7) == "file://") {
      // Use FileInputNode for local files
      std::string filePath = url.substr(7);
      spdlog::debug("Creating FileInputNode for local file: {}", filePath);
      nodeChain.emplace_back(std::make_shared<FileInputNode>(id, filePath));
    } else {
      // Use AudioGraphHttpStream for network streams
      spdlog::debug("Creating AudioGraphHttpStream for URL: {}", url);
      const auto buffering = AudioPlayer::httpBuffering(config, format);
      nodeChain.emplace_back(std::make_shared<AudioGraphHttpStream>(
          id, url, buffering.buffer, buffering.request,
          std::chrono::seconds(
              value_or(config, "input.http.stall_timeout",
                       AudioGraphHttpStream::DEFAULT_STALL_TIMEOUT.count())),
          value_or(config, "input.http.max_redirects",
                   AudioGraphHttpStream::DEFAULT_MAX_REDIRECTS)));
    }

    auto output = (*decoder)();
    output->connectTo(nodeChain.back(), range);
    nodeChain.emplace_back(std::move(output));
  }

  using DecoderFactory = std::function<std::shared_ptr<SourceStreamDecoder>()>;

  /// Builds the decoder for `format` onto an input, or says why `config`
  /// cannot play it, decided before any input is opened.
  std::expected<DecoderFactory, std::string>
  decoderFor(const Config &config,
             std::span<const StreamAudioFormat> deviceFormats,
             std::function<bool()> nativeDsdAllowed, const AudioFormat format,
             size_t startOffsetMs) const {
    switch (format) {
    case AudioFormat::FormatLivePcm:
      if (startOffsetMs)
        return std::unexpected("Live PCM cannot start at an offset");
      return [id = id] { return std::make_shared<LivePcmStreamDecoder>(id); };
    case AudioFormat::FormatDsd: {
      const auto mode =
          value_or(config, "output.dsd_mode", std::string("disabled"));
      if (mode == "disabled")
        return std::unexpected(DSD_DISABLED_ERROR);
      // PCM is refused from the formats the converter picks its rate from.
      return containing<DsdContainer>(
          value_or(config, "decoder.dsd.buffer_size", DSD_BUFFER_SIZE),
          startOffsetMs,
          [device = value_or(config, "output.alsa.device",
                             std::string("default")),
           mode, nativeDsdAllowed, direct = directOutput(config),
           converted = std::vector(deviceFormats.begin(), deviceFormats.end())](
              unsigned rate, unsigned channels) {
            if (direct && mode != "native" && mode != "dop")
              return chooseDirectDsdOutput(probeOutput(device),
                                           nativeDsdAllowed(), rate, channels);
            if (mode == "pcm")
              return chooseDsdOutput({.formats = converted}, mode, rate,
                                     channels);
            if (mode == "auto") {
              const bool allowed = nativeDsdAllowed();
              return chooseAutomaticDsdOutput(
                  allowed ? probeOutput(device) : OutputCapabilities{},
                  converted, allowed, rate, channels);
            }
            return chooseDsdOutput(probeOutput(device), mode, rate, channels);
          });
    }
    case AudioFormat::FormatFlac:
      return decoding<FlacStreamDecoder>(
          value_or(config, "decoder.flac.buffer_size", FLAC_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatMpeg:
      return decoding<Mp3StreamDecoder>(
          value_or(config, "decoder.mpeg.buffer_size", MPEG_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatWav:
      return containing<WavContainer>(
          value_or(config, "decoder.wav.buffer_size", WAV_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatVorbis:
      return decoding<VorbisStreamDecoder>(
          value_or(config, "decoder.vorbis.buffer_size", VORBIS_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatMusepack:
      return decoding<MusepackStreamDecoder>(
          value_or(config, "decoder.musepack.buffer_size",
                   MUSEPACK_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatMp4:
      return decoding<Mp4StreamDecoder>(
          value_or(config, "decoder.aac.buffer_size", AAC_BUFFER_SIZE),
          startOffsetMs);
    case AudioFormat::FormatAdts:
      return decoding<AdtsStreamDecoder>(
          value_or(config, "decoder.aac.buffer_size", AAC_BUFFER_SIZE),
          startOffsetMs);
    default:
      return std::unexpected("Unsupported stream format");
    }
  }

  template <typename Decoder>
  DecoderFactory decoding(size_t bufferSize, size_t startOffsetMs) const {
    return [id = id, bufferSize, startOffsetMs] {
      return std::make_shared<Decoder>(id, bufferSize, startOffsetMs);
    };
  }

  /// A ContainerStreamDecoder around the `Format` that `args` construct.
  template <typename Format, typename... Args>
  DecoderFactory containing(size_t bufferSize, size_t startOffsetMs,
                            Args... args) const {
    return [id = id, bufferSize, startOffsetMs, args...] {
      return std::make_shared<ContainerStreamDecoder>(
          id, std::make_unique<Format>(args...), bufferSize, startOffsetMs);
    };
  }

  StreamNodes(StreamNodes &&other)
      : nodeChain(std::move(other.nodeChain)), url(std::move(other.url)),
        id(other.id) {}

  ~StreamNodes() {
    for (NodeChain::reverse_iterator rit = nodeChain.rbegin();
         rit != nodeChain.rend(); ++rit) {
      auto inputNode = std::dynamic_pointer_cast<AudioGraphInputNode>(*rit);
      if (inputNode) {
        ++rit;
        if (rit != nodeChain.rend()) {
          inputNode->disconnect(*rit);
        }
      }
    }
  }
};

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
      deviceFormats(
          probeOutput(
              value_or(config, "output.alsa.device", std::string("default")),
              speakerMap ? speakerMap->channels : kPcmDeviceChannels)
              .formats),
      liveFir(std::move(fir)),
      dspStage(std::make_shared<DspStage>(
          liveFir, dspProcessorFor(config, deviceFormats, liveFir))),
      outputStage(std::make_shared<OutputStage>(
          deviceFormats, std::random_device{}(), std::move(firRates),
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
  spdlog::debug("Appending stream id={} url={} startOffset={}ms", id, url,
                startOffsetMs);
  StreamNodes newStream(
      id, url, currentStreamConfig(), deviceFormats,
      [emitter = std::weak_ptr<const AlsaAudioEmitter>(audioEmitter)] {
        const auto alive = emitter.lock();
        return alive && alive->dsdIsAllowed();
      },
      format, startOffsetMs, range);
  streamSwitcher->connectTo(newStream.nodeChain.back());
  audioEmitter->connectTo(outputStage);
  streamNodesList.emplace_back(std::move(newStream));
}

void AudioPlayer::remove(StreamId id) {
  auto stream = std::find_if(streamNodesList.begin(), streamNodesList.end(),
                             [id](const StreamNodes &s) { return s.id == id; });
  if (stream != streamNodesList.end()) {
    audioEmitter->cut(id);
    outputStage->discardRoomEq(id);
    streamSwitcher->disconnect(stream->nodeChain.back());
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

AudioPlayer::HttpBuffering AudioPlayer::httpBuffering(const Config &config,
                                                      AudioFormat format) {
  switch (format) {
  case FormatLivePcm:
    // Paced by its producer: one open-ended request, and little held back.
    return {16384, 0};
  case FormatDsd: {
    const size_t buffer =
        value_or(config, "input.http.dsd_buffer_size", DSD_HTTP_BUFFER_SIZE);
    return {buffer, buffer / 2};
  }
  default:
    return {value_or(config, "input.http.buffer_size", HTTP_BUFFER_SIZE),
            value_or(config, "input.http.chunk_size", CHUNK_SIZE)};
  }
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
    streamSwitcher->disconnect(streamNodes.nodeChain.back());
  }
  streamNodesList.clear();
}

void AudioPlayer::cleanUpFinishedStreams() {
  // A finished stream may still be heard, and seeking it must work until then.
  const auto heard = audioEmitter->getState().streamId;
  bool reachedHeard = false;
  for (auto it = streamNodesList.begin(); it != streamNodesList.end();) {
    reachedHeard = reachedHeard || it->id == heard;
    const auto state = it->nodeChain.back()->getState().state;
    if (isInvalidState(state) &&
        !(reachedHeard && state == AudioGraphNodeState::FINISHED)) {
      // Keep switcher state in sync: removing the stream from our bookkeeping
      // alone is not enough, it must be disconnected from the switcher too.
      streamSwitcher->disconnect(it->nodeChain.back());
      it = streamNodesList.erase(it);
    } else {
      ++it;
    }
  }
}
