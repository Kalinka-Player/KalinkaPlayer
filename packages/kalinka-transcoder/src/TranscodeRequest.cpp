#include "TranscodeRequest.h"

#include "SmbFile.h"
#include "kalinka/renderer/v1/renderer.pb.h"

#include <algorithm>
#include <string_view>

namespace {
constexpr unsigned kMinRate = 8000;
constexpr unsigned kMaxRate = 768000;

std::optional<unsigned> stated(uint32_t value) {
  return value ? std::optional<unsigned>(value) : std::nullopt;
}

std::optional<OutputCodec> codecOf(std::string_view mediaType) {
  for (const auto codec : {OutputCodec::Flac, OutputCodec::Wav})
    if (mediaType == mediaTypeOf(codec))
      return codec;
  return std::nullopt;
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
  return codec == OutputCodec::Flac ? "audio/flac" : "audio/wav";
}

const std::vector<std::string> &outputMediaTypes() {
  static const std::vector<std::string> types{mediaTypeOf(OutputCodec::Flac),
                                              mediaTypeOf(OutputCodec::Wav)};
  return types;
}

std::expected<TranscodeRequest, std::string>
parseTranscode(const kalinka::renderer::v1::TranscodeOpen &open) {
  const auto &source = open.source();
  const auto &wanted = open.output();
  TranscodeRequest request;
  request.uri = source.uri();
  request.startOffsetMs = source.start_offset_ms();

  const auto scheme = request.uri.substr(0, request.uri.find("://"));
  if (scheme.size() == request.uri.size() ||
      !std::ranges::contains(sourceSchemes(), scheme))
    return std::unexpected("Unsupported source scheme");
  if (carriesUser(request.uri))
    return std::unexpected("A source URI must not carry credentials");
  if (scheme == "smb" && !parseSmbUri(request.uri))
    return std::unexpected("An SMB source must name a file on a share");
  request.format = audioFormatOf(source.mime_type(), source.uri());
  if (request.format == AudioFormat::FormatUnsupported)
    return std::unexpected("Unsupported source format");
  // The DASH reader fetches the manifest and every segment by HTTP itself.
  if (request.format == AudioFormat::FormatDash && !scheme.starts_with("http"))
    return std::unexpected("A DASH source must be read over HTTP");
  if (source.has_frame_range())
    request.range = FrameRange{source.frame_range().start_frame(),
                               source.frame_range().end_frame(),
                               source.frame_range().sample_rate_hz()};
  request.smb = {open.smb().username(), open.smb().password(),
                 open.smb().domain()};

  const auto codec = codecOf(wanted.media_type());
  if (!codec)
    return std::unexpected("Unsupported output media type");
  request.output = {*codec, stated(wanted.sample_rate_hz()),
                    stated(wanted.channels()),
                    stated(wanted.bits_per_sample())};
  const auto &output = request.output;
  if (output.sampleRate &&
      (*output.sampleRate < kMinRate || *output.sampleRate > kMaxRate))
    return std::unexpected("Unsupported output sample rate");
  if (output.channels && *output.channels > 2)
    return std::unexpected("Unsupported output channel count");
  if (output.bits && *output.bits != 16 && *output.bits != 24 &&
      !(*output.bits == 32 && *codec == OutputCodec::Wav))
    return std::unexpected("Unsupported output bit depth");
  return request;
}
