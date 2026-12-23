#pragma once

#include "AudioFormat.h"
#include "AudioInfo.h"

#include <cstdint>
#include <expected>
#include <optional>
#include <string>
#include <vector>

namespace kalinka::renderer::v1 {
class TranscodeOpen;
}

/// Who a share is read as; an empty username is a guest.
struct SmbCredentials {
  std::string username;
  std::string password;
  std::string domain;
};

enum class OutputCodec { Flac, Wav };

/// What a transcode puts out; an unset property stays as the source has it.
struct TranscodeOutput {
  OutputCodec codec = OutputCodec::Flac;
  std::optional<unsigned> sampleRate;
  std::optional<unsigned> channels;
  std::optional<unsigned> bits;
};

/// One track, and what to turn it into.
struct TranscodeRequest {
  std::string uri;
  AudioFormat format = AudioFormat::FormatUnsupported;
  size_t startOffsetMs = 0;
  std::optional<FrameRange> range;
  SmbCredentials smb;
  TranscodeOutput output;
};

/// The URI schemes and media types this build takes, as Hello states them.
const std::vector<std::string> &sourceSchemes();
const std::vector<std::string> &outputMediaTypes();
const char *mediaTypeOf(OutputCodec codec);

/**
 * @brief Reads a request off the wire.
 * @return The request, or why it can never be served. Nothing is opened, so
 * one that is returned may still name a source that cannot be read. The reason
 * never quotes the URI, which can carry a signed query.
 */
std::expected<TranscodeRequest, std::string>
parseTranscode(const kalinka::renderer::v1::TranscodeOpen &open);
