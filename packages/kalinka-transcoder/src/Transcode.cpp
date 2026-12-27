#include "Transcode.h"

#include "FramePlan.h"
#include "SmbInputNode.h"
#include "VorbisEncoder.h"
#include "dsp/dsd/DsdPcmRate.h"
#include "dsp/dsd/DsdToPcmProcessor.h"

#include <spdlog/spdlog.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <limits>
#include <numeric>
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
constexpr auto kReadTimeout = std::chrono::seconds(20);
constexpr auto kReadPoll = std::chrono::milliseconds(250);

void checkWait(std::stop_token stop, const Playback::ReaderPresent &present,
               std::chrono::steady_clock::time_point deadline) {
  if (stop.stop_requested())
    throw Transcode::Cancelled{};
  if (present && !present())
    throw std::runtime_error("The audio reader disconnected");
  if (std::chrono::steady_clock::now() >= deadline)
    throw std::runtime_error("Source timed out");
}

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
  if (wanted.codec != OutputCodec::Wav && wanted.codec != OutputCodec::Music)
    bits = std::min(bits, kMaxFlacBits);
  return {outputRate(wanted, decoded.sampleRate),
          wanted.channels.value_or(decoded.channels),
          wanted.bits.value_or(bits)};
}

uint32_t rendererHistory(const TranscodeRequest &request, PcmFormat output,
                         uint64_t origin, uint64_t ratio, const auto &anchorFor) {
  if (!request.generation || output.channels != 2 ||
      request.output.codec == OutputCodec::Wav)
    return 0;
  const auto found = request.historyByRate.find(output.sampleRate);
  if (found == request.historyByRate.end())
    return 0;
  const auto earliest = request.history.empty()
                            ? request.inputFrame
                            : request.history.front().inputFrame;
  const auto covered = [&](uint32_t frames) {
    return scaleFrames(anchorFor(origin - frames).input, ratio, 1) >= earliest;
  };
  uint32_t wanted = std::min<uint64_t>(origin, found->second);
  if (!earliest || covered(wanted))
    return wanted;
  // A truncated predecessor list must still cover the phase reset.
  uint32_t available = 0;
  while (wanted - available > 1) {
    const auto mid = std::midpoint(available, wanted);
    if (covered(mid))
      available = mid;
    else
      wanted = mid;
  }
  return available;
}

std::optional<uint64_t> lastOffset(const StreamInfo &info, bool seekable) {
  if (!seekable || !info.streamSize)
    return {};
  const auto last = (static_cast<__uint128_t>(info.streamSize) * 1000 - 1) /
                    info.format.sampleRate;
  if (last > UINT64_MAX)
    throw std::overflow_error("Source duration out of range");
  return uint64_t(last);
}

/// @brief A seek on the output clock and its phase-aligned input interval.
struct ConversionPlan {
  PcmFormat output;
  uint64_t origin, transport, start, discard;
  uint32_t prefix;
  uint64_t coverage;
};

ConversionPlan planConversion(const TranscodeRequest &request,
                              const StreamAudioFormat &format,
                              const StreamAudioFormat &intermediate,
                              uint64_t ratio, uint64_t dsdHistory,
                              std::optional<uint64_t> last) {
  const auto output = outputFormat(request.output, intermediate);
  if (request.outputFrame &&
      (request.startOffsetMs || request.approximateStart))
    throw std::invalid_argument("Conflicting offsets");
  auto origin = request.outputFrame.value_or(
      scaleFrames(request.startOffsetMs, output.sampleRate, 1000));
  if (origin && !last)
    throw std::runtime_error("Source cannot seek");
  if (request.startOffsetMs && (!last || request.startOffsetMs > *last))
    throw std::runtime_error("Start offset is past the end");

  const auto base = PcmConverter::framesFor(
      request.inputFrame / ratio, intermediate.sampleRate, output.sampleRate);
  if (origin > UINT64_MAX - base)
    throw std::overflow_error("Invalid frame origin");
  origin += base;
  const uint64_t history =
      dsdHistory +
      (intermediate.sampleRate == output.sampleRate
           ? 0
           : 8192ull * std::max(1u, (intermediate.sampleRate +
                                     output.sampleRate - 1) /
                                        output.sampleRate));
  const auto anchorFor = [&](uint64_t target) {
    return FramePlan::seek(target, intermediate.sampleRate, output.sampleRate,
                           history);
  };
  const auto prefix = rendererHistory(request, output, origin, ratio, anchorFor);
  const auto transport = origin - prefix;
  const auto reset = anchorFor(transport);
  const auto from = intermediate.sampleRate;
  const auto to = output.sampleRate;
  const auto dsp = request.historyByRate.find(to);
  const auto local = dsp == request.historyByRate.end() ? 0 : dsp->second;
  // Allow one phase period and one output frame for rounding at a join.
  const uint64_t coverage = history || local
      ? scaleFrames(history + from / std::gcd(from, to) +
                        scaleFrames(uint64_t(local) + 1, from, to) + 1,
                    ratio, 1)
      : 0;
  const auto start = request.approximateStart
      ? scaleFrames(request.startOffsetMs, format.sampleRate, 1000)
      : scaleFrames(reset.input, ratio, 1);
  return {output, origin, transport, start, request.approximateStart ? 0 : reset.discard,
          prefix, coverage};
}

std::string codecName(OutputCodec codec) {
  switch (codec) {
  case OutputCodec::Flac:
    return "FLAC";
  case OutputCodec::Music:
  case OutputCodec::Wav:
    return "PCM";
  case OutputCodec::Vorbis:
    return "Ogg Vorbis";
  }
  std::unreachable();
}

/// What @p codec does to the samples; nothing for PCM, which is sent as it is.
std::optional<SignalStep> encodingTo(OutputCodec codec) {
  if (codec == OutputCodec::Wav || codec == OutputCodec::Music)
    return std::nullopt;
  const bool lossless = codec != OutputCodec::Vorbis;
  const auto detail =
      lossless ? "lossless" : std::string("lossy, ") + VorbisEncoder::kBitrate;
  return SignalStep{kEncode, "Encoding", codecName(codec) + ", " + detail,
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

std::unique_ptr<StreamNodes> openInput(const TranscodeRequest &request) {
  return std::make_unique<StreamNodes>(
      kStream, request.uri, decodingFor(request), dsdToConvert, request.format,
      request.approximateStart ? request.startOffsetMs : 0, request.range,
      inputFor(request));
}

Transcode::Transcode(const TranscodeRequest &request, std::stop_token stop,
                     std::shared_ptr<Playback> playback, DecoderInput::Factory open)
    : input(std::move(open)), playback(std::move(playback)),
      occurrence(request.occurrence) {
  const auto opened = std::chrono::steady_clock::now();
  const auto original = input.select(request, stop);
  const auto decoded = std::chrono::steady_clock::now();
  spdlog::info("Decoder ready in {} ms, rate {} Hz, generation {}",
               std::chrono::duration_cast<std::chrono::milliseconds>(decoded - opened).count(),
               original.format.sampleRate, request.generation);
  const auto &format = original.format;
  described.source = format;
  described.lastStartOffsetMs = lastOffset(original, input.canSeek());
  StreamAudioFormat intermediate = format;
  double gain = 1;
  if (isDsd(format.sampleFormat)) {
    const auto &wanted = request.output.dsd;
    auto multiple = wanted.rateMultiple;
    if (!multiple)
      multiple = directMultiple(format.dsdSampleRate, request.output);
    dsd = std::make_unique<DsdToPcmProcessor>(std::vector<StreamAudioFormat>{},
                                              multiple, wanted.filter);
    if (!dsd->handles(format))
      throw std::runtime_error("Unsupported DSD rate");
    intermediate = dsd->output(format).format;
    ratio = dsd->output(format).ratio;
    priming = dsd->start(format);
    drainFrames = priming * ratio;
    gain = std::pow(10.0, wanted.gainDb / 20.0);
    described.path.steps = dsd->describe(format).steps;
  }
  frameBytes = sampleSize(format.sampleFormat) * format.channels;
  const auto plan = planConversion(request, format, intermediate, ratio,
                                   dsd ? dsd->historyFor(format) * 2 : 0,
                                   described.lastStartOffsetMs);
  const auto &output = plan.output;
  described.output = output;
  origin = plan.origin;
  inputFrames = plan.start;
  discard = plan.discard;
  described.historyFrames = plan.prefix;
  described.seekHistoryFrames = plan.coverage;
  const auto transportOrigin = plan.transport;
  exactTimeline = !request.approximateStart;
  converter.emplace(intermediate, output, gain, transportOrigin - discard);
  std::optional<uint64_t> frames;
  if (original.streamSize && !original.sizeEstimated) {
    if (original.streamSize > UINT64_MAX - request.inputFrame)
      throw std::overflow_error("Invalid source interval");
    const auto total = converter->framesFor(
        (request.inputFrame + original.streamSize) / ratio);
    if (origin > total)
      throw std::runtime_error("Start frame is past the end");
    frames = total - origin;
  }
  auto begin = request.inputFrame;
  if (inputFrames < begin) {
    preroll.push_back(request);
    preroll.back().history.clear();
    for (auto it = request.history.rbegin(); it != request.history.rend();
         ++it) {
      begin = it->inputFrame;
      if (begin <= inputFrames) {
        if (input.select(*it, stop).format != format)
          throw std::runtime_error("Seek history changed format");
        break;
      }
      preroll.push_back(*it);
    }
    if (inputFrames < begin)
      throw std::runtime_error("Insufficient seek history");
  }
  if (!request.approximateStart && inputFrames != begin) {
    const auto beforeSeek = std::chrono::steady_clock::now();
    input.seek(inputFrames - begin);
    const auto elapsed = std::chrono::steady_clock::now() - beforeSeek;
    spdlog::info("Decoder seek to {} ms took {} ms, generation {}",
                 request.startOffsetMs,
                 std::chrono::duration_cast<std::chrono::milliseconds>(elapsed).count(),
                 request.generation);
  }
  if (request.lengthMs) {
    limit = scaleFrames(*request.lengthMs, output.sampleRate, 1000);
    if (frames)
      frames = std::min(*frames, *limit);
  }
  if (frames)
    described.durationMs = scaleFrames(*frames, 1000, output.sampleRate);
  const auto converting = converter->describe();
  described.path.steps.insert(described.path.steps.end(), converting.begin(),
                              converting.end());
  if (auto encoding = encodingTo(request.output.codec))
    described.path.steps.push_back(std::move(*encoding));
  described.path.steps.push_back(sentAs(request.output.codec, output));
  if (frames)
    *frames += described.historyFrames;
  encoder = makeEncoder(request.output.codec, output,
                        this->playback ? std::nullopt : frames,
                        request.generation, transportOrigin);
}

Transcode::~Transcode() = default;

DecoderInput::~DecoderInput() { releaseInput(); }

void DecoderInput::seek(uint64_t frame) {
  if (frame && (frame > SIZE_MAX || inputs.seekTo(frame) != frame))
    throw std::runtime_error("Decoder did not reach seek anchor");
}

void DecoderInput::releaseInput() {
  if (source) {
    inputs.disconnect(source->output());
    source.reset();
  }
}

StreamInfo DecoderInput::select(const TranscodeRequest &request,
                             std::stop_token stop,
                             const Playback::ReaderPresent &present,
                             PreparedInput prepared) {
  if (prepared.nodes.valid()) {
    const auto deadline = std::chrono::steady_clock::now() + kReadTimeout;
    while (prepared.nodes.wait_for(kReadPoll) != std::future_status::ready)
      checkWait(stop, present, deadline);
    auto next = prepared.nodes.get();
    inputs.connectTo(next->output());
    releaseInput();
    source = std::move(next);
  } else {
    // Without a prefetch reservation the next decoder reuses this slot.
    releaseInput();
    source = open(request);
    inputs.connectTo(source->output());
  }
  inputs.acceptSourceChange();
  await(1, stop, present);
  const auto state = inputs.getState();
  if (state.error)
    throw std::runtime_error(state.error->message);
  if (!state.streamInfo)
    throw std::runtime_error("The source holds no audio");
  return *state.streamInfo;
}

void Transcode::convert(const uint8_t *data, size_t frames) {
  if (!dsd) {
    converter->process({data, frames * frameBytes}, samples);
    return;
  }
  const auto channels = described.source.channels;
  converted.resize((frames / ratio + 1) * channels);
  const auto made =
      dsd->process(data, reinterpret_cast<uint8_t *>(converted.data()), frames);
  const auto skip = std::min<uint64_t>(priming, made);
  priming -= skip;
  converter->process(
      {reinterpret_cast<const uint8_t *>(converted.data() + skip * channels),
       (made - skip) * channels * sizeof(double)},
      samples);
}

bool Transcode::advance(std::stop_token stop,
                        const Playback::ReaderPresent &present) {
  if (!preroll.empty()) {
    if (inputFrames != preroll.back().inputFrame)
      throw std::runtime_error("Seek history changed length");
    const auto info = input.select(preroll.back(), stop, present);
    preroll.pop_back();
    if (info.format != described.source)
      throw std::runtime_error("Seek history changed format");
    return true;
  }
  if (!playback)
    return false;
  auto next = playback->take(stop, present);
  const auto end = converter->framesFor(inputFrames / ratio);
  if (end < origin)
    throw std::runtime_error("Source ended before seek target");
  Crossing crossing{
      occurrence, next.occurrence, end - origin, next.revision, {},
      {},         inputFrames};
  if (next.request) {
    try {
      const auto info = input.select(*next.request, stop, present, std::move(next.prepared));
      if (info.format != described.source)
        throw std::runtime_error("Incompatible successor");
      crossing.lastStartOffsetMs = lastOffset(info, input.canSeek());
      if (info.streamSize && !info.sizeEstimated)
        crossing.durationMs = info.durationMs();
      occurrence = next.occurrence;
    } catch (const std::exception &) {
      if (present && !present())
        throw;
      crossing.error = "Successor unavailable or incompatible";
      crossing.occurrence = 0;
    }
  }
  playback->crossed(crossing);
  return crossing.occurrence != 0;
}

bool Transcode::next(std::vector<uint8_t> &out, std::stop_token stop,
                     const Playback::ReaderPresent &present) {
  if (stop.stop_requested())
    throw Cancelled{};
  if (playback)
    playback->wait(stop, present);
  samples.clear();
  const auto block = kBlockFrames * frameBytes;
  const auto held = input.await(block, stop, present);
  bool more = held != 0;
  if (held) {
    pcm.resize(std::min(held, block));
    const auto got = input.read(pcm.data(), pcm.size());
    if (got % frameBytes || got / frameBytes > UINT64_MAX - inputFrames)
      throw std::runtime_error("Invalid source frame count");
    inputFrames += got / frameBytes;
    convert(pcm.data(), got / frameBytes);
  } else {
    if (advance(stop, present))
      return true;
    if (dsd)
      convert(nullptr, drainFrames);
    std::optional<uint64_t> end;
    if (exactTimeline)
      end = converter->framesFor(inputFrames / ratio);
    converter->finish(samples, end);
  }
  const auto channels = described.output.channels;
  const auto skip = std::min<uint64_t>(discard, samples.size() / channels);
  discard -= skip;
  auto ready = std::span(samples).subspan(skip * channels);
  if (limit && ready.size() / channels >= *limit - emitted) {
    ready = ready.first((*limit - emitted) * channels);
    more = false;
  }
  emitted += ready.size() / channels;
  encoder->encode(ready, out);
  if (!more) {
    if (discard)
      throw std::runtime_error("Source ended before seek target");
    encoder->finish(out);
  }
  return more;
}

size_t DecoderInput::await(size_t bytes, const std::stop_token &stop,
                        const Playback::ReaderPresent &present) {
  const auto deadline = std::chrono::steady_clock::now() + kReadTimeout;
  for (;;) {
    const auto held = inputs.waitForDataFor(stop, kReadPoll, bytes);
    if (held && !stop.stop_requested())
      return held;
    checkWait(stop, present, deadline);
    const auto state = inputs.getState();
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
