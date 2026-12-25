#include "Transcode.h"

#include "SmbInputNode.h"
#include "VorbisEncoder.h"
#include "dsp/DspStage.h"
#include "dsp/dsd/DsdPcmRate.h"
#include "dsp/dsd/DsdToPcmProcessor.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <limits>
#include <stdexcept>
#include <utility>

namespace {
constexpr StreamId kStream = 1;
constexpr size_t kBlockFrames = 4096;
constexpr unsigned kComputedBits = 24;
constexpr unsigned kMaxFlacBits = 24;
constexpr unsigned kUsualDsdMultiple = 4;
constexpr unsigned kFullBandRate = 44100;
/// Read ahead of a stretch, whose surplus is thrown away at its end.
constexpr size_t kStretchReadAhead = 256 * 1024;
constexpr const char *kEncode = "encode";
constexpr const char *kSent = "sent";

InputFactory inputFor(const TranscodeRequest &request) {
  return [credentials = request.smb, other = fileOrHttpInput({}),
          readAhead =
              request.lengthMs ? kStretchReadAhead : SmbInputNode::kReadAhead](
             StreamId id, const std::string &url,
             AudioFormat format) -> std::shared_ptr<AudioGraphOutputNode> {
    if (url.starts_with("smb://"))
      return std::make_shared<SmbInputNode>(id, url, credentials, readAhead);
    return other(id, url, format);
  };
}

Config decodingFor(const TranscodeRequest &request) {
  Config config;
  if (request.lengthMs)
    for (const std::string codec :
         {"aac", "dsd", "flac", "mpeg", "musepack", "vorbis", "wav"})
      config["decoder." + codec + ".buffer_size"] =
          std::to_string(kStretchReadAhead);
  if (request.approximateStart)
    config["decoder.mpeg.exact_seek"] = "false";
  return config;
}

StreamAudioFormat dsdToConvert(unsigned rate, unsigned channels) {
  return {rate / 8, channels, 1, DSD_RAW, rate};
}

/// The rate that keeps most of @p own among those the output may have.
unsigned outputRate(const TranscodeOutput &output, unsigned own) {
  const auto wanted = output.sampleRate.value_or(own);
  const auto limit = output.sampleRate
                         ? std::numeric_limits<unsigned>::max()
                         : output.maxSampleRate.value_or(
                               std::numeric_limits<unsigned>::max());
  std::optional<unsigned> whole, higher, highest;
  for (const unsigned rate : output.sampleRates) {
    if (rate > limit)
      continue;
    if (wanted % rate == 0 && rate >= std::min(wanted, kFullBandRate))
      whole = std::max(whole.value_or(0), rate);
    if (rate > wanted)
      higher = std::min(higher.value_or(rate), rate);
    highest = std::max(highest.value_or(0), rate);
  }
  for (const auto &chosen : {whole, higher, highest})
    if (chosen)
      return *chosen;
  return std::min(wanted, limit);
}

/// The multiple of the DSD base rate that needs no further resampling, if any.
std::optional<unsigned> directMultiple(unsigned dsdRate,
                                       const TranscodeOutput &output) {
  const auto base = dsdBaseRate(dsdRate);
  const auto wanted = outputRate(output, base * kUsualDsdMultiple);
  for (const unsigned multiple : {1u, 2u, 4u, 8u})
    if (wanted == base * multiple)
      return multiple;
  return std::nullopt;
}

PcmFormat outputFormat(const TranscodeOutput &wanted,
                       const StreamAudioFormat &decoded) {
  unsigned bits = isFloat(decoded.sampleFormat)
                      ? kComputedBits
                      : unsigned(sampleBits(decoded.sampleFormat));
  if (wanted.codec != OutputCodec::Wav)
    bits = std::min(bits, kMaxFlacBits);
  return {outputRate(wanted, decoded.sampleRate),
          wanted.channels.value_or(decoded.channels),
          wanted.bits.value_or(bits)};
}

std::string codecName(OutputCodec codec) {
  switch (codec) {
  case OutputCodec::Flac:
    return "FLAC";
  case OutputCodec::Wav:
    return "PCM";
  case OutputCodec::Vorbis:
    return "Ogg Vorbis";
  }
  std::unreachable();
}

/// What @p codec does to the samples; nothing for PCM, which is sent as it is.
std::optional<SignalStep> encodingTo(OutputCodec codec) {
  if (codec == OutputCodec::Wav)
    return std::nullopt;
  const bool lossless = codec != OutputCodec::Vorbis;
  return SignalStep{kEncode, "Encoding",
                    codecName(codec) + ", " +
                        (lossless ? "lossless" : VorbisEncoder::kBitrate),
                    lossless};
}

/// The stream as it is sent, which ends the transcoder's part of the path.
SignalStep sentAs(OutputCodec codec, const PcmFormat &format) {
  auto summary = codecName(codec) + ", " + pcmRateText(format.sampleRate);
  if (codec != OutputCodec::Vorbis)
    summary += ", " + std::to_string(format.bits) + "-bit";
  return {kSent, "Sent to output", summary, true};
}
} // namespace

Transcode::Transcode(const TranscodeRequest &request, std::stop_token stop)
    : source(kStream, request.uri, decodingFor(request), dsdToConvert,
             request.format, request.startOffsetMs, request.range,
             inputFor(request)),
      decoded(source.output()) {
  await(1, stop);
  double gain = 1.0;
  const auto original = heldFormat();
  described.source = original.format;
  if (original.streamSize && source.output()->canSeek())
    described.lastStartOffsetMs =
        (original.streamSize * 1000 - 1) / original.format.sampleRate;
  auto frames = framesLeft(request, original);
  if (const auto &format = original.format; isDsd(format.sampleFormat)) {
    const auto &wanted = request.output.dsd;
    auto multiple = wanted.rateMultiple;
    if (!multiple)
      multiple = directMultiple(format.dsdSampleRate, request.output);
    dsd = std::make_shared<DspStage>(std::make_shared<DsdToPcmProcessor>(
        std::vector<StreamAudioFormat>{}, multiple, wanted.filter));
    dsd->connectTo(source.output());
    decoded = dsd;
    gain = std::pow(10.0, wanted.gainDb / 20.0);
    await(1, stop);
    described.path.steps = dsd->describe(format).steps;
  }
  const auto info = heldFormat();
  if (isDsd(info.format.sampleFormat))
    throw std::runtime_error("Unsupported DSD rate");
  if (frames && dsd)
    *frames /= original.format.sampleRate / info.format.sampleRate;
  if (request.lengthMs)
    framesWanted = uint64_t(*request.lengthMs) * info.format.sampleRate / 1000;
  if (frames)
    frames = std::min(*frames, framesWanted);
  frameBytes = sampleSize(info.format.sampleFormat) * info.format.channels;

  const auto output = outputFormat(request.output, info.format);
  converter.emplace(info.format, output, gain);
  if (frames) {
    frames = converter->framesFor(*frames);
    described.durationMs = *frames * 1000 / output.sampleRate;
  }
  described.output = output;
  const auto converting = converter->describe();
  described.path.steps.insert(described.path.steps.end(), converting.begin(),
                              converting.end());
  if (auto encoding = encodingTo(request.output.codec))
    described.path.steps.push_back(std::move(*encoding));
  described.path.steps.push_back(sentAs(request.output.codec, output));
  encoder = makeEncoder(request.output.codec, output, frames);
}

Transcode::~Transcode() {
  if (dsd)
    dsd->disconnect(source.output());
}

bool Transcode::next(std::vector<uint8_t> &out, std::stop_token stop) {
  samples.clear();
  const auto block =
      size_t(std::min<uint64_t>(kBlockFrames, framesWanted)) * frameBytes;
  auto held = block ? await(block, stop) : 0;
  held -= held % frameBytes;
  if (!held) {
    converter->finish(samples);
    encoder->encode(samples, out);
    encoder->finish(out);
    return false;
  }
  pcm.resize(std::min(held, block));
  const auto got = decoded->read(pcm.data(), pcm.size());
  framesWanted -= got / frameBytes;
  converter->process(std::span(pcm).first(got), samples);
  encoder->encode(samples, out);
  return true;
}

size_t Transcode::await(size_t bytes, const std::stop_token &stop) {
  for (;;) {
    const auto held = decoded->waitForData(stop, bytes);
    if (stop.stop_requested())
      throw Cancelled{};
    if (held)
      return held;
    const auto state = decoded->getState();
    switch (state.state) {
    case AudioGraphNodeState::FINISHED:
      return 0;
    case AudioGraphNodeState::ERROR:
      throw std::runtime_error(state.error ? state.error->message
                                           : "The source failed");
    case AudioGraphNodeState::STOPPED:
      throw std::runtime_error("The source stopped");
    default:
      break;
    }
  }
}

std::optional<uint64_t> Transcode::framesLeft(const TranscodeRequest &request,
                                              const StreamInfo &source) {
  if (!source.streamSize || source.sizeEstimated)
    return std::nullopt;
  const auto start =
      uint64_t(request.startOffsetMs) * source.format.sampleRate / 1000;
  return source.streamSize - std::min<uint64_t>(start, source.streamSize);
}

StreamInfo Transcode::heldFormat() const {
  const auto state = decoded->getState();
  if (state.error)
    throw std::runtime_error(state.error->message);
  if (!state.streamInfo)
    throw std::runtime_error("The source holds no audio");
  return *state.streamInfo;
}
