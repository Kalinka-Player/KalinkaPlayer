#pragma once

#include "AudioFormat.h"
#include "AudioInfo.h"
#include "dsp/dsd/DsdGainSetting.h"
#include "dsp/dsd/DsdOptions.h"

#include <cstdint>
#include <expected>
#include <optional>
#include <string>
#include <vector>

namespace kalinka::transcoder::v1 {
class Open;
}

/// Who a share is read as; an empty username is a guest.
struct SmbCredentials {
  std::string username;
  std::string password;
  std::string domain;
};

enum class OutputCodec { Flac, Wav, Vorbis };

/// How DSD becomes PCM; what is unset is chosen for the track.
struct DsdConversion {
  std::optional<unsigned> rateMultiple; ///< Of its family's base rate.
  std::optional<DsdFilter> filter;
  double gainDb = dsdGainDb("safe");
};

/// What a transcode puts out; an unset property stays as the source has it.
struct TranscodeOutput {
  OutputCodec codec = OutputCodec::Flac;
  std::optional<unsigned> sampleRate;
  std::optional<unsigned> channels;
  std::optional<unsigned> bits;
  DsdConversion dsd;
  std::optional<unsigned> maxSampleRate; ///< Only when sampleRate is unset.
  std::vector<unsigned> sampleRates;     ///< Those it may have; empty for any.
};

/// One track, and what to turn it into.
struct TranscodeRequest {
  std::string uri;
  AudioFormat format = AudioFormat::FormatUnsupported;
  size_t startOffsetMs = 0;
  std::optional<unsigned> lengthMs; ///< Unset, all there is from the start on.
  bool approximateStart = false;    ///< Near startOffsetMs will do.
  std::optional<FrameRange> range;
  SmbCredentials smb;
  TranscodeOutput output;
};

/// The URI schemes a source may have.
const std::vector<std::string> &sourceSchemes();
const char *mediaTypeOf(OutputCodec codec);

/**
 * @brief Reads a request off the wire.
 * @return The request, or why it can never be served. Nothing is opened, so
 * one that is returned may still name a source that cannot be read. The reason
 * never quotes the URI, which can carry a signed query.
 */
std::expected<TranscodeRequest, std::string>
parseTranscode(const kalinka::transcoder::v1::Open &open);
