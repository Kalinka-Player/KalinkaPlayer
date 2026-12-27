#include "AudioEncoder.h"

#include "VorbisEncoder.h"

#include <FLAC++/encoder.h>

#include <array>
#include <limits>
#include <stdexcept>
#include <string>
#include <utility>

namespace {
// Past it libFLAC works much harder for a percent or two of size.
constexpr unsigned kFlacCompression = 3;

/// Owns callback storage even when the reader leaves before the final block.
class FlacEncoder final : public AudioEncoder, private FLAC::Encoder::Stream {
public:
  FlacEncoder(const PcmFormat &format, std::optional<uint64_t> frames)
      : channels(format.channels), shift(32 - format.bits) {
    if (!FLAC__format_sample_rate_is_valid(format.sampleRate))
      throw std::runtime_error("FLAC cannot carry this sample rate");
    set_streamable_subset(
        FLAC__format_sample_rate_is_subset(format.sampleRate));
    set_channels(format.channels);
    set_bits_per_sample(format.bits);
    set_sample_rate(format.sampleRate);
    set_compression_level(kFlacCompression);
    set_total_samples_estimate(frames.value_or(0));
  }

  ~FlacEncoder() override {
    // The base class finishes too, but calls a write_callback() gone by then.
    FLAC::Encoder::Stream::finish();
  }

  void encode(std::span<const int32_t> samples,
              std::vector<uint8_t> &out) override {
    begin();
    aligned.assign(samples.begin(), samples.end());
    for (auto &sample : aligned)
      sample >>= shift;
    if (!process_interleaved(aligned.data(), aligned.size() / channels))
      fail();
    append(out);
  }

  void finish(std::vector<uint8_t> &out) override {
    begin();
    if (!FLAC::Encoder::Stream::finish())
      fail();
    append(out);
  }

private:
  const unsigned channels;
  const unsigned shift;
  bool started = false;
  std::vector<int32_t> aligned;
  std::vector<uint8_t> encoded;

  void begin() {
    if (!std::exchange(started, true) &&
        init() != FLAC__STREAM_ENCODER_INIT_STATUS_OK)
      fail();
  }

  void append(std::vector<uint8_t> &out) {
    if (out.empty())
      out.swap(encoded);
    else {
      out.insert(out.end(), encoded.begin(), encoded.end());
      encoded.clear();
    }
  }

  [[noreturn]] void fail() {
    throw std::runtime_error(std::string("FLAC encoding failed: ") +
                             get_state().as_cstring());
  }

  FLAC__StreamEncoderWriteStatus write_callback(const FLAC__byte buffer[],
                                                size_t bytes, uint32_t,
                                                uint32_t) override {
    encoded.insert(encoded.end(), buffer, buffer + bytes);
    return FLAC__STREAM_ENCODER_WRITE_STATUS_OK;
  }
};

void put(std::vector<uint8_t> &out, uint64_t value, unsigned bytes) {
  for (unsigned i = 0; i < bytes; ++i)
    out.push_back(uint8_t(value >> (8 * i)));
}

/// @brief KALPCM2 records carry absolute frame numbers and an explicit end.
class MusicEncoder final : public AudioEncoder {
public:
  MusicEncoder(PcmFormat format, uint64_t epoch, uint64_t origin)
      : format(format), epoch(epoch), frame(origin) {}

  void encode(std::span<const int32_t> samples,
              std::vector<uint8_t> &out) override {
    if (!std::exchange(started, true)) {
      constexpr char magic[] = "KALPCM2";
      out.insert(out.end(), magic, magic + 8);
      put(out, format.sampleRate, 4);
      put(out, format.channels, 2);
      put(out, format.bits == 16 ? 1 : format.bits == 24 ? 2 : 4, 2);
      put(out, epoch, 8);
      put(out, frame, 8);
    }
    while (!samples.empty()) {
      const size_t count =
          std::min<size_t>(samples.size() / format.channels, 4096);
      if (!count || count > UINT64_MAX - frame)
        throw std::runtime_error("Invalid music frame count");
      const size_t size = count * format.channels;
      put(out, frame, 8);
      put(out, count, 4);
      put(out, size * (format.bits / 8), 4);
      for (int32_t sample : samples.first(size))
        put(out, uint32_t(sample) >> (32 - format.bits), format.bits / 8);
      samples = samples.subspan(size);
      frame += count;
    }
  }

  void finish(std::vector<uint8_t> &out) override {
    encode({}, out);
    put(out, frame, 8);
    put(out, 0, 8);
  }

private:
  const PcmFormat format;
  const uint64_t epoch;
  uint64_t frame;
  bool started = false;
};

class WavEncoder final : public AudioEncoder {
public:
  WavEncoder(const PcmFormat &format, std::optional<uint64_t> frames)
      : format(format), frames(frames) {}

  void encode(std::span<const int32_t> samples,
              std::vector<uint8_t> &out) override {
    begin(out);
    for (const auto sample : samples)
      put(out, uint32_t(sample) >> (32 - format.bits), format.bits / 8);
  }

  void finish(std::vector<uint8_t> &out) override { begin(out); }

private:
  static constexpr uint32_t kUnknownSize = std::numeric_limits<uint32_t>::max();
  static constexpr uint32_t kHeaderPastRiffSize = 36;
  const PcmFormat format;
  const std::optional<uint64_t> frames;
  bool started = false;

  static void tag(std::vector<uint8_t> &out, const char (&name)[5]) {
    out.insert(out.end(), name, name + 4);
  }

  void begin(std::vector<uint8_t> &out) {
    if (std::exchange(started, true))
      return;
    const uint32_t frameBytes = format.channels * format.bits / 8;
    const bool fits =
        frames && *frames <= (kUnknownSize - kHeaderPastRiffSize) / frameBytes;
    const uint32_t data = fits ? uint32_t(*frames * frameBytes) : kUnknownSize;
    tag(out, "RIFF");
    put(out, fits ? data + kHeaderPastRiffSize : kUnknownSize, 4);
    tag(out, "WAVE");
    tag(out, "fmt ");
    put(out, 16, 4);
    put(out, 1, 2);
    put(out, format.channels, 2);
    put(out, format.sampleRate, 4);
    put(out, format.sampleRate * frameBytes, 4);
    put(out, frameBytes, 2);
    put(out, format.bits, 2);
    tag(out, "data");
    put(out, data, 4);
  }
};
} // namespace

std::unique_ptr<AudioEncoder> makeEncoder(OutputCodec codec,
                                          const PcmFormat &format,
                                          std::optional<uint64_t> frames,
                                          uint64_t epoch, uint64_t origin) {
  switch (codec) {
  case OutputCodec::Flac:
    return std::make_unique<FlacEncoder>(format, frames);
  case OutputCodec::Vorbis:
    return std::make_unique<VorbisEncoder>(format);
  case OutputCodec::Music:
    return std::make_unique<MusicEncoder>(format, epoch, origin);
  case OutputCodec::Wav:
    break;
  }
  return std::make_unique<WavEncoder>(format, frames);
}
