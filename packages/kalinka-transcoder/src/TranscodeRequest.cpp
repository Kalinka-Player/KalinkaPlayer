#include "TranscodeRequest.h"

#include "SmbFile.h"
#include "dsp/dsd/DsdFilterSetting.h"
#include "dsp/dsd/DsdPcmRate.h"
#include "kalinka/transcoder/v1/transcoder.pb.h"

#include <algorithm>
#include <stdexcept>
#include <string_view>

namespace {
constexpr unsigned kMinRate = 8000;
constexpr unsigned kMaxRate = 768000;

std::optional<unsigned> stated(uint32_t value) {
  return value ? std::optional<unsigned>(value) : std::nullopt;
}

std::optional<OutputCodec> codecOf(std::string_view mediaType) {
  for (const auto codec : {OutputCodec::Flac, OutputCodec::Wav, OutputCodec::Vorbis})
    if (mediaType == mediaTypeOf(codec))
      return codec;
  return std::nullopt;
}

/// @throws std::invalid_argument for a value no renderer setting has.
DsdConversion dsdConversion(const kalinka::transcoder::v1::DsdToPcm &wanted) {
  const auto valueOr = [](const std::string &value, const char *unset) {
    return value.empty() ? std::string(unset) : value;
  };
  return {dsdPcmMultiple(valueOr(wanted.pcm_rate(), "auto")),
          dsdFilterSetting(valueOr(wanted.filter(), "auto")),
          dsdGainDb(valueOr(wanted.gain(), "safe"))};
}

/// Whether the authority of @p uri, past its scheme, names a user.
bool carriesUser(std::string_view uri) {
  const auto rest = uri.substr(uri.find("://") + 3);
  // '?' and '#' mean nothing in an SMB URI, so they do not end its server.
  const auto *ends = uri.starts_with("smb:") ? "/" : "/?#";
  return rest.substr(0, rest.find_first_of(ends)).contains('@');
}
} // namespace

const std::vector<std::string> &sourceSchemes() {
  static const std::vector<std::string> schemes{"http", "https", "file", "smb"};
  return schemes;
}

const char *mediaTypeOf(OutputCodec codec) {
  switch (codec) {
  case OutputCodec::Flac:
    return "audio/flac";
  case OutputCodec::Vorbis:
    return "audio/ogg";
  case OutputCodec::Wav:
    break;
  }
  return "audio/wav";
}

std::expected<TranscodeRequest, std::string>
parseTranscode(const kalinka::transcoder::v1::Open &open) {
  const auto &source = open.source();
  const auto &wanted = open.output();
  TranscodeRequest request;
  request.uri = source.uri();
  request.startOffsetMs = source.start_offset_ms();
  request.approximateStart = source.approximate_start();
  if (source.has_length_ms()) {
    if (!source.length_ms())
      return std::unexpected("A length must not be zero");
    request.lengthMs = source.length_ms();
  }

  const auto scheme = request.uri.substr(0, request.uri.find("://"));
  if (scheme.size() == request.uri.size() ||
      !std::ranges::contains(sourceSchemes(), scheme))
    return std::unexpected("Unsupported source scheme");
  if (carriesUser(request.uri))
    return std::unexpected("A source URI must not carry credentials");
  if (scheme == "smb" && !parseSmbUri(request.uri))
    return std::unexpected("An SMB source must name a file on a share");
  request.format = audioFormatOf(source.mime_type(), source.uri());
  // Live PCM is paced by whoever plays it, which this never does.
  if (request.format == AudioFormat::FormatUnsupported ||
      request.format == AudioFormat::FormatLivePcm)
    return std::unexpected("Unsupported source format");
  // The DASH reader fetches the manifest and every segment by HTTP itself.
  if (request.format == AudioFormat::FormatDash && !scheme.starts_with("http"))
    return std::unexpected("A DASH source must be read over HTTP");
  if (source.has_frame_range())
    request.range = FrameRange{source.frame_range().start_frame(),
                               source.frame_range().end_frame(),
                               source.frame_range().sample_rate_hz()};
  request.smb = {source.smb().username(), source.smb().password(),
                 source.smb().domain()};

  const auto codec = codecOf(wanted.media_type());
  if (!codec)
    return std::unexpected("Unsupported output media type");
  request.output = {*codec,
                    stated(wanted.sample_rate_hz()),
                    stated(wanted.channels()),
                    stated(wanted.bits_per_sample()),
                    {},
                    stated(wanted.max_sample_rate_hz())};
  try {
    request.output.dsd = dsdConversion(wanted.dsd());
  } catch (const std::invalid_argument &error) {
    return std::unexpected(std::string("Unsupported output: ") + error.what());
  }
  auto &output = request.output;
  // A device may take more than is ever made here.
  if (output.maxSampleRate)
    output.maxSampleRate = std::min(*output.maxSampleRate, kMaxRate);
  for (const unsigned rate : wanted.sample_rates_hz())
    if (rate >= kMinRate && rate <= kMaxRate)
      output.sampleRates.push_back(rate);
  const auto carried = [](std::optional<unsigned> rate) {
    return !rate || (*rate >= kMinRate && *rate <= kMaxRate);
  };
  if (!carried(output.sampleRate) || !carried(output.maxSampleRate))
    return std::unexpected("Unsupported output sample rate");
  if (output.channels && *output.channels > 2)
    return std::unexpected("Unsupported output channel count");
  if (output.bits && *output.bits != 16 && *output.bits != 24 &&
      !(*output.bits == 32 && *codec == OutputCodec::Wav))
    return std::unexpected("Unsupported output bit depth");
  return request;
}
