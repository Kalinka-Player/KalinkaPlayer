#pragma once

#include "AudioEncoder.h"

#include <vorbis/codec.h>

/// Ogg Vorbis at about 256 kbit/s. The same input gives the same bytes.
class VorbisEncoder final : public AudioEncoder {
public:
  static constexpr const char *kBitrate = "about 256 kbit/s";

  /// @throws std::runtime_error for an unsupported rate.
  explicit VorbisEncoder(const PcmFormat &format);
  ~VorbisEncoder() override;
  VorbisEncoder(const VorbisEncoder &) = delete;
  VorbisEncoder &operator=(const VorbisEncoder &) = delete;

  void encode(std::span<const int32_t> samples,
              std::vector<uint8_t> &out) override;
  void finish(std::vector<uint8_t> &out) override;

private:
  const unsigned channels;
  std::vector<int32_t> pending;
  ogg_int64_t pageEnd = 0;
  bool started = false;
  vorbis_info info{};
  vorbis_comment comment{};
  vorbis_dsp_state dsp{};
  vorbis_block block{};
  ogg_stream_state stream{};

  void begin(std::vector<uint8_t> &out);
  void submit(std::vector<uint8_t> &out);
  void drain(std::vector<uint8_t> &out);
};
