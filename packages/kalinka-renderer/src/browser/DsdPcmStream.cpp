#include "browser/DsdPcmStream.h"

#include "dsp/dsd/DsdFilterSetting.h"
#include "dsp/dsd/DsdPcmRate.h"

#include <algorithm>
#include <cstring>
#include <stdexcept>

namespace {
constexpr uint8_t kIdle = 0x69;
/// Bytes per channel the container hands out at most, and the tail is
/// flushed with at a time.
constexpr size_t kBlockBytes = 4096, kFlushBytes = 512;

/// What a reader throws when the bytes handed over end before a read does.
struct ShortRead {};

class SpanReader final : public ByteReader {
public:
  explicit SpanReader(std::span<const uint8_t> bytes) : bytes(bytes) {}
  void readExact(void *dest, size_t count) override {
    if (count > bytes.size() - at)
      throw ShortRead{};
    std::memcpy(dest, bytes.data() + at, count);
    at += count;
  }
  uint64_t position() const override { return at; }

private:
  std::span<const uint8_t> bytes;
  size_t at = 0;
};

StreamAudioFormat rawTransport(unsigned rate, unsigned channels) {
  return {rate / 8, channels, 8, DSD_RAW, rate};
}
} // namespace

std::unique_ptr<DsdPcmStream>
DsdPcmStream::open(std::span<const uint8_t> head, const std::string &rate,
                   const std::string &filter) {
  std::unique_ptr<DsdPcmStream> stream(new DsdPcmStream());
  SpanReader reader(head);
  ContainerFormat::Header header;
  try {
    header = stream->container.parseHeader(reader);
  } catch (const ShortRead &) {
    return nullptr;
  }
  stream->audioStart = reader.position();
  stream->channels_ = header.info.format.channels;
  stream->dsdRate_ = header.info.format.dsdSampleRate;
  stream->pcmRate_ = dsdPcmMultiple(rate).value_or(2) * dsdBaseRate(stream->dsdRate_);
  const auto lowpass = dsdFilterSetting(filter).value_or(
      automaticDsdFilter(stream->dsdRate_));
  const DsdToPcm::Spec spec{stream->dsdRate_, stream->pcmRate_,
                            stream->channels_,
                            lowpass,
                            DsdBitOrder::MsbFirst};
  if (!DsdToPcm::converts(spec))
    throw std::runtime_error(dsdRateName(stream->dsdRate_) +
                             " cannot be converted to PCM");
  stream->converter = std::make_unique<DsdToPcm>(spec);
  // Not info.streamSize: an unsigned long, 32 bits in WebAssembly. A
  // transport frame of DSD_RAW is one byte of each channel.
  stream->frames_ = header.audioBytes / stream->channels_ * 8 /
                    stream->converter->ratio();
  const size_t room = stream->converter->maxFrames(kBlockBytes);
  stream->planes.assign(stream->channels_, std::vector<double>(room));
  stream->pending.resize(stream->channels_);
  for (auto &plane : stream->planes)
    stream->targets.push_back(plane.data());
  stream->seek(0);
  return stream;
}

DsdPcmStream::DsdPcmStream() : container(rawTransport) {}

uint64_t DsdPcmStream::seek(uint64_t frame) {
  const uint64_t target = std::min(frame, frames_);
  // Past the furthest back any frame reaches, so the first frame kept has
  // the same history as when converted from the start.
  const uint64_t warm = 2 * uint64_t(converter->latency()) + 16;
  first = target > warm ? target - warm : 0;
  made = 0;
  kept = taken = target;
  done = false;
  carry.clear();
  for (auto &channel : pending)
    channel.clear();
  converter->reset();
  return audioStart + container.seek(first * converter->ratio() / 8);
}

void DsdPcmStream::feed(std::span<const uint8_t> bytes) {
  if (done)
    return;
  carry.insert(carry.end(), bytes.begin(), bytes.end());
  size_t at = 0;
  while (!done) {
    SpanReader reader(std::span<const uint8_t>(carry).subspan(at));
    std::vector<uint8_t> block;
    try {
      // A read that runs short changes nothing in the container.
      block = container.nextBlock(reader);
    } catch (const ShortRead &) {
      break;
    }
    at += reader.position();
    if (block.empty())
      done = true;
    else
      convert(block.data(), block.size() / channels_);
  }
  carry.erase(carry.begin(), carry.begin() + at);
  if (!done)
    return;
  carry.clear();
  const std::vector<uint8_t> idle(kFlushBytes * channels_, kIdle);
  while (kept < frames_)
    convert(idle.data(), kFlushBytes);
}

void DsdPcmStream::convert(const uint8_t *in, size_t bytes) {
  const size_t count = converter->process(in, bytes, targets.data());
  // The frame of the stream the first one made here stands for.
  const int64_t at = int64_t(first + made) - int64_t(converter->latency());
  made += count;
  const int64_t from = std::max(int64_t(kept), at);
  const int64_t to = std::min(int64_t(frames_), at + int64_t(count));
  if (to <= from)
    return;
  for (unsigned c = 0; c < channels_; ++c)
    pending[c].insert(pending[c].end(), planes[c].begin() + (from - at),
                      planes[c].begin() + (to - at));
  kept = uint64_t(to);
}

size_t DsdPcmStream::take(double *const *out, size_t count) {
  count = std::min(count, ready());
  for (unsigned c = 0; c < channels_; ++c) {
    std::copy_n(pending[c].begin(), count, out[c]);
    pending[c].erase(pending[c].begin(), pending[c].begin() + count);
  }
  taken += count;
  return count;
}
