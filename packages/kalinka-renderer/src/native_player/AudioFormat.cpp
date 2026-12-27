#include "AudioFormat.h"

#include <algorithm>
#include <cctype>
#include <string_view>
#include <unordered_map>

namespace {
AudioFormat formatOfSuffix(std::string_view path) {
  if (path.ends_with(".mpd")) {
    return AudioFormat::FormatDash;
  }
  if (path.ends_with(".m4a") || path.ends_with(".mp4")) {
    return AudioFormat::FormatMp4;
  }
  if (path.ends_with(".aac")) {
    return AudioFormat::FormatAdts;
  }
  if (path.ends_with(".dsf") || path.ends_with(".dff"))
    return AudioFormat::FormatDsd;
  if (path.ends_with(".flac")) {
    return AudioFormat::FormatFlac;
  }
  if (path.ends_with(".mp3")) {
    return AudioFormat::FormatMpeg;
  }
  if (path.ends_with(".wav") || path.ends_with(".wave")) {
    return AudioFormat::FormatWav;
  }
  if (path.ends_with(".ogg") || path.ends_with(".oga")) {
    return AudioFormat::FormatVorbis;
  }
  // A URL may carry the "+" of an MPEGplus-era name percent-encoded.
  if (path.ends_with(".mpc") || path.ends_with(".mpp") ||
      path.ends_with(".mp+") || path.ends_with(".mp%2b"))
    return AudioFormat::FormatMusepack;
  return AudioFormat::FormatUnsupported;
}
} // namespace

AudioFormat audioFormatOf(const std::string &mimeType, const std::string &uri) {
  auto lower = [](std::string value) {
    std::transform(value.begin(), value.end(), value.begin(),
                   [](unsigned char c) { return std::tolower(c); });
    return value;
  };
  const auto mimeValue = lower(mimeType);
  std::string_view mime(mimeValue);
  mime = mime.substr(0, mime.find(';'));
  const auto first = mime.find_first_not_of(" \t\r\n");
  mime = first == std::string_view::npos
             ? std::string_view{}
             : mime.substr(first, mime.find_last_not_of(" \t\r\n") - first + 1);
  static const std::unordered_map<std::string_view, AudioFormat> declared = {
      {"application/vnd.kalinka.music-pcm", AudioFormat::FormatMusicPcm},
      {"application/vnd.kalinka.pcm", AudioFormat::FormatLivePcm},
      {"application/dash+xml", AudioFormat::FormatDash},
      {"audio/mp4", AudioFormat::FormatMp4},
      {"audio/m4a", AudioFormat::FormatMp4},
      {"audio/x-m4a", AudioFormat::FormatMp4},
      {"mp4", AudioFormat::FormatMp4},
      {"m4a", AudioFormat::FormatMp4},
      {"audio/aac", AudioFormat::FormatAdts},
      {"audio/x-aac", AudioFormat::FormatAdts},
      {"audio/aacp", AudioFormat::FormatAdts},
      {"aac", AudioFormat::FormatAdts},
      {"audio/dsf", AudioFormat::FormatDsd},
      {"audio/x-dsf", AudioFormat::FormatDsd},
      {"audio/dff", AudioFormat::FormatDsd},
      {"audio/x-dff", AudioFormat::FormatDsd},
      {"audio/dsd", AudioFormat::FormatDsd},
      {"audio/mpeg", AudioFormat::FormatMpeg},
      {"audio/mp3", AudioFormat::FormatMpeg},
      {"audio/x-mp3", AudioFormat::FormatMpeg},
      {"audio/x-mpeg", AudioFormat::FormatMpeg},
      {"audio/mpeg3", AudioFormat::FormatMpeg},
      {"audio/x-mpeg-3", AudioFormat::FormatMpeg},
      {"mpeg", AudioFormat::FormatMpeg},
      {"mp3", AudioFormat::FormatMpeg},
      {"audio/flac", AudioFormat::FormatFlac},
      {"audio/x-flac", AudioFormat::FormatFlac},
      {"application/x-flac", AudioFormat::FormatFlac},
      {"flac", AudioFormat::FormatFlac},
      {"audio/wav", AudioFormat::FormatWav},
      {"audio/x-wav", AudioFormat::FormatWav},
      {"audio/wave", AudioFormat::FormatWav},
      {"audio/vnd.wave", AudioFormat::FormatWav},
      {"wav", AudioFormat::FormatWav},
      {"audio/ogg", AudioFormat::FormatVorbis},
      {"audio/x-ogg", AudioFormat::FormatVorbis},
      {"application/ogg", AudioFormat::FormatVorbis},
      {"application/x-ogg", AudioFormat::FormatVorbis},
      {"audio/vorbis", AudioFormat::FormatVorbis},
      {"audio/x-vorbis", AudioFormat::FormatVorbis},
      {"audio/x-vorbis+ogg", AudioFormat::FormatVorbis},
      {"ogg", AudioFormat::FormatVorbis},
      {"vorbis", AudioFormat::FormatVorbis},
      {"audio/x-musepack", AudioFormat::FormatMusepack},
      {"audio/musepack", AudioFormat::FormatMusepack},
      {"audio/x-mpc", AudioFormat::FormatMusepack},
      {"musepack", AudioFormat::FormatMusepack},
      {"mpc", AudioFormat::FormatMusepack},
  };
  if (const auto found = declared.find(mime); found != declared.end()) {
    return found->second;
  }
  // A declared type outranks the URL suffix, even one no decoder handles.
  if (!mime.empty() && mime != "application/octet-stream") {
    return AudioFormat::FormatUnsupported;
  }
  const auto whole = lower(uri);
  // In a file:// or smb:// path '?' and '#' may be part of a name.
  if (!whole.starts_with("http"))
    if (const auto format = formatOfSuffix(whole);
        format != AudioFormat::FormatUnsupported)
      return format;
  return formatOfSuffix(whole.substr(0, whole.find_first_of("?#")));
}
