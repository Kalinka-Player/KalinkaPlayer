#include "StreamNodes.h"

#include "AdtsStreamDecoder.h"
#include "AudioGraphHttpStream.h"
#include "ContainerStreamDecoder.h"
#include "DashStreamDecoder.h"
#include "FileInputNode.h"
#include "FlacStreamDecoder.h"
#include "LivePcmStreamDecoder.h"
#include "Log.h"
#include "Mp3StreamDecoder.h"
#include "Mp4StreamDecoder.h"
#include "MusepackStreamDecoder.h"
#include "SineWaveNode.h"
#include "VorbisStreamDecoder.h"
#include "WavContainer.h"
#include <charconv>

#include <algorithm>
#include <cstdlib>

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

/**
 * @brief Stands in for a source the graph cannot decode.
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

std::chrono::seconds stallTimeout(const Config &config) {
  return std::chrono::seconds(
      value_or(config, "input.http.stall_timeout",
               AudioGraphHttpStream::DEFAULT_STALL_TIMEOUT.count()));
}

long maxRedirects(const Config &config) {
  return value_or(config, "input.http.max_redirects",
                  AudioGraphHttpStream::DEFAULT_MAX_REDIRECTS);
}

using DecoderFactory = std::function<std::shared_ptr<SourceStreamDecoder>()>;

/// Builds the decoder for one format onto an input, or says why it cannot,
/// decided before any input is opened.
class DecoderChoice {
public:
  DecoderChoice(StreamId id, const Config &config, size_t startOffsetMs)
      : id(id), config(config), startOffsetMs(startOffsetMs) {}

  std::expected<DecoderFactory, std::string>
  forFormat(AudioFormat format, const DsdOutput &dsd,
            std::string_view url) const {
    switch (format) {
    case AudioFormat::FormatMusicPcm: {
      const auto at = url.find("?epoch=");
      if (startOffsetMs || at == url.npos)
        return std::unexpected("Missing music epoch or invalid offset");
      uint64_t epoch = 0;
      const auto end = url.data() + url.size();
      const auto parsed = std::from_chars(url.data() + at + 7, end, epoch);
      if (parsed.ec != std::errc{} || parsed.ptr != end || !epoch)
        return std::unexpected("Invalid music epoch");
      return [id = id, epoch] {
        return std::make_shared<LivePcmStreamDecoder>(id, epoch);
      };
    }
    case AudioFormat::FormatLivePcm:
      if (startOffsetMs)
        return std::unexpected("Live PCM cannot start at an offset");
      return [id = id] { return std::make_shared<LivePcmStreamDecoder>(id); };
    case AudioFormat::FormatDsd:
      if (!dsd)
        return std::unexpected(dsd.error());
      return containing<DsdContainer>("dsd", DSD_BUFFER_SIZE, *dsd);
    case AudioFormat::FormatFlac:
      return decoding<FlacStreamDecoder>("flac", FLAC_BUFFER_SIZE);
    case AudioFormat::FormatMpeg:
      return decoding<Mp3StreamDecoder>(
          "mpeg", MPEG_BUFFER_SIZE,
          value_or(config, "decoder.mpeg.exact_seek", true)
              ? Mp3Seek::Exact
              : Mp3Seek::Estimated);
    case AudioFormat::FormatWav:
      return containing<WavContainer>("wav", WAV_BUFFER_SIZE);
    case AudioFormat::FormatVorbis:
      return decoding<VorbisStreamDecoder>("vorbis", VORBIS_BUFFER_SIZE);
    case AudioFormat::FormatMusepack:
      return decoding<MusepackStreamDecoder>("musepack", MUSEPACK_BUFFER_SIZE);
    case AudioFormat::FormatMp4:
      return decoding<Mp4StreamDecoder>("aac", AAC_BUFFER_SIZE);
    case AudioFormat::FormatAdts:
      return decoding<AdtsStreamDecoder>("aac", AAC_BUFFER_SIZE);
    default:
      return std::unexpected("Unsupported stream format");
    }
  }

private:
  const StreamId id;
  const Config &config;
  const size_t startOffsetMs;

  size_t bufferSize(const std::string &codec, size_t fallback) const {
    return value_or(config, "decoder." + codec + ".buffer_size", fallback);
  }

  template <typename Decoder, typename... Args>
  DecoderFactory decoding(const char *codec, size_t fallback,
                          Args... args) const {
    return [id = id, size = bufferSize(codec, fallback),
            startOffsetMs = startOffsetMs, args...] {
      return std::make_shared<Decoder>(id, size, startOffsetMs, args...);
    };
  }

  /// A ContainerStreamDecoder around the `Format` that `args` construct.
  template <typename Format, typename... Args>
  DecoderFactory containing(const char *codec, size_t fallback,
                            Args... args) const {
    return [id = id, size = bufferSize(codec, fallback),
            startOffsetMs = startOffsetMs, args...] {
      return std::make_shared<ContainerStreamDecoder>(
          id, std::make_unique<Format>(args...), size, startOffsetMs);
    };
  }
};
} // namespace

HttpBuffering httpBuffering(const Config &config, AudioFormat format) {
  switch (format) {
  case FormatMusicPcm:
    return {512 * 1024, 0};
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

InputFactory fileOrHttpInput(const Config &config) {
  return [config](StreamId id, const std::string &url, AudioFormat format)
             -> std::shared_ptr<AudioGraphOutputNode> {
    constexpr std::string_view kFile = "file://";
    if (url.starts_with(kFile)) {
      const auto path = url.substr(kFile.size());
      spdlog::debug("Creating FileInputNode for local file: {}", path);
      return std::make_shared<FileInputNode>(id, path);
    }
    spdlog::debug("Creating AudioGraphHttpStream for stream {}", id);
    const auto buffering = httpBuffering(config, format);
    return std::make_shared<AudioGraphHttpStream>(
        id, url, buffering.buffer, buffering.request, stallTimeout(config),
        maxRedirects(config));
  };
}

StreamNodes::StreamNodes(StreamId id, const std::string &url,
                         const Config &config, const DsdOutput &dsd,
                         AudioFormat format, size_t startOffsetMs,
                         std::optional<FrameRange> range,
                         const InputFactory &openInput)
    : url(url), id(id) {
  const bool tone = url.starts_with("tone://");
  if (range && ((format != AudioFormat::FormatFlac &&
                 format != AudioFormat::FormatWav) ||
                tone)) {
    nodeChain.emplace_back(std::make_shared<UnsupportedStreamNode>(
        id, "Unsupported format for a track frame range"));
    return;
  }
  if (tone) {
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
        startOffsetMs, stallTimeout(config), maxRedirects(config)));
    return;
  }

  const auto decoder =
      DecoderChoice(id, config, startOffsetMs).forFormat(format, dsd, url);
  if (!decoder) {
    nodeChain.emplace_back(
        std::make_shared<UnsupportedStreamNode>(id, decoder.error()));
    return;
  }
  nodeChain.emplace_back(openInput(id, url, format));
  auto output = (*decoder)();
  output->connectTo(nodeChain.back(), range);
  nodeChain.emplace_back(std::move(output));
}

StreamNodes::~StreamNodes() {
  for (auto rit = nodeChain.rbegin(); rit != nodeChain.rend(); ++rit) {
    const auto source = std::next(rit);
    if (source == nodeChain.rend())
      break;
    if (const auto node = std::dynamic_pointer_cast<AudioGraphInputNode>(*rit))
      node->disconnect(*source);
  }
}
