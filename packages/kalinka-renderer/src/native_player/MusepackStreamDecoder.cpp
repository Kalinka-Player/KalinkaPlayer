#include "MusepackStreamDecoder.h"

#include <algorithm>
#include <limits>
#include <span>
#include <stdexcept>
#include <type_traits>

static_assert(std::is_same_v<MPC_SAMPLE_FORMAT, float>,
              "libmpcdec must be built for float output");

namespace {
// Each move of an HTTP source is a new request, and libmpcdec makes many.
constexpr uint64_t kReadThroughBytes = 256 * 1024;
constexpr auto kMaxOffset = uint64_t(std::numeric_limits<mpc_int32_t>::max());
// An SV8 audio packet holding nothing: its key, then a size that is all header.
constexpr std::array<uint8_t, 3> kEmptyAudioBlock{'A', 'P', 3};

mpc_int32_t offsetOrFailure(uint64_t offset) {
  return offset > kMaxOffset ? -1 : mpc_int32_t(offset);
}

mpc_int32_t emptyAudioBlocks(void *data, mpc_int32_t size) {
  auto *bytes = static_cast<uint8_t *>(data);
  for (mpc_int32_t at = 0; at < size; ++at)
    bytes[at] = kEmptyAudioBlock[size_t(at) % kEmptyAudioBlock.size()];
  return std::max(size, 0);
}
} // namespace

MusepackStreamDecoder::MusepackStreamDecoder(std::optional<StreamId> streamId,
                                             size_t bufferSize,
                                             size_t startOffsetMs)
    : AudioGraphNode(streamId), SourceStreamDecoder(bufferSize, startOffsetMs),
      reader{.read = readCallback,
             .seek = seekCallback,
             .tell = tellCallback,
             .get_size = sizeCallback,
             .canseek = canSeekCallback,
             .data = this} {}

MusepackStreamDecoder::~MusepackStreamDecoder() { stop(); }

void MusepackStreamDecoder::forget() {
  demux.reset();
  reopenBeforeSeek = false;
}

StreamInfo MusepackStreamDecoder::open() {
  openDemuxer();
  mpc_streaminfo info;
  mpc_demux_get_info(demux.get(), &info);
  // A source that only reads on answers a move with where it already stands.
  uint8_t last;
  setSeekable(sourceLength() && sourcePosition() &&
              reposition(sourcePosition() - 1) && readSome(&last, 1) == 1);
  return {.format = {.sampleRate = info.sample_freq,
                     .channels = info.channels,
                     .bitsPerSample = 32,
                     .sampleFormat = AudioSampleFormat::PCM_FLOAT32_LE},
          .streamType = StreamType::FRAMES,
          .streamSize = static_cast<unsigned long>(std::max<mpc_int64_t>(
              0, mpc_streaminfo_get_length_samples(&info))),
          .prebufferMs = sourcePrebufferMs()};
}

void MusepackStreamDecoder::openDemuxer() {
  demux.reset(mpc_demux_init(&reader));
  check(demux ? MPC_STATUS_OK : MPC_STATUS_FAIL, "open");
}

bool MusepackStreamDecoder::decodeNext() {
  mpc_frame_info frame{};
  frame.buffer = pcm.data();
  check(mpc_demux_decode(demux.get(), &frame), "decode");
  if (frame.bits == -1)
    return false;
  write(std::span(reinterpret_cast<const uint8_t *>(pcm.data()),
                  frame.samples * streamInfo().format.channels *
                      sizeof(MPC_SAMPLE_FORMAT)));
  return true;
}

void MusepackStreamDecoder::seekSource(uint64_t frame) {
  // A stalled read must not hold the caller, and a later seek may cut it short.
  answerSeek();
  if (reopenBeforeSeek) {
    demux.reset();
    if (!reposition(0))
      throw std::runtime_error("Musepack stream could not be reopened");
    openDemuxer();
    reopenBeforeSeek = false;
  }
  seeking = true;
  const auto status = mpc_demux_seek_sample(demux.get(), frame);
  seeking = false;
  check(status, "seek");
}

void MusepackStreamDecoder::close() { demux.reset(); }

mpc_int32_t MusepackStreamDecoder::readInput(void *data, mpc_int32_t size) {
  // libmpcdec takes a short read for the end of the file.
  const auto count = readSome(data, size_t(std::max(size, 0)));
  // Checked here, as an HTTP source knows its length only once bytes arrive.
  if (sourceLength() > kMaxOffset)
    throw std::runtime_error("Musepack file is larger than 2 GiB");
  return mpc_int32_t(count);
}

bool MusepackStreamDecoder::seekInput(mpc_int32_t offset) {
  if (offset < 0)
    return false;
  const auto target = uint64_t(offset);
  const auto position = sourcePosition();
  if (target < position)
    return reposition(target);
  // Where the source cannot move, reading on still gets there.
  if (target - position > kReadThroughBytes && reposition(target))
    return true;
  std::array<uint8_t, 4096> skipped;
  for (auto left = target - position; left;) {
    const auto count =
        readSome(skipped.data(), std::min<uint64_t>(left, skipped.size()));
    if (!count)
      return false;
    left -= count;
  }
  return true;
}

mpc_int32_t MusepackStreamDecoder::readCallback(mpc_reader *reader, void *data,
                                                mpc_int32_t size) noexcept {
  auto &self = *static_cast<MusepackStreamDecoder *>(reader->data);
  if (!self.callbackFailed()) {
    try {
      return self.readInput(data, size);
    } catch (...) {
      self.keepCallbackFailure();
    }
  }
  return self.seeking ? emptyAudioBlocks(data, size) : 0;
}

mpc_bool_t MusepackStreamDecoder::seekCallback(mpc_reader *reader,
                                               mpc_int32_t offset) noexcept {
  auto &self = *static_cast<MusepackStreamDecoder *>(reader->data);
  if (!self.callbackFailed()) {
    try {
      if (self.seekInput(offset))
        return MPC_TRUE;
      // mpc_demux_seek_sample reads on after a move that failed.
      if (self.seeking)
        self.keepCallbackFailure(std::make_exception_ptr(
            std::runtime_error("Musepack seek failed")));
    } catch (...) {
      self.keepCallbackFailure();
    }
  }
  // While seeking, the reads that follow hand out empty audio blocks.
  return self.seeking ? MPC_TRUE : MPC_FALSE;
}

mpc_int32_t MusepackStreamDecoder::tellCallback(mpc_reader *reader) noexcept {
  return offsetOrFailure(
      static_cast<MusepackStreamDecoder *>(reader->data)->sourcePosition());
}

mpc_int32_t MusepackStreamDecoder::sizeCallback(mpc_reader *reader) noexcept {
  return offsetOrFailure(
      static_cast<MusepackStreamDecoder *>(reader->data)->sourceLength());
}

mpc_bool_t MusepackStreamDecoder::canSeekCallback(mpc_reader *reader) noexcept {
  return static_cast<MusepackStreamDecoder *>(reader->data)->sourceLength()
             ? MPC_TRUE
             : MPC_FALSE;
}

void MusepackStreamDecoder::check(mpc_status status, const char *operation) {
  if (callbackFailed()) {
    reopenBeforeSeek = true;
    rethrowCallbackFailure();
  }
  if (status != MPC_STATUS_OK)
    throw std::runtime_error(std::string("Musepack ") + operation + " failed");
}
