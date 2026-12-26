#include "FlacStreamDecoder.h"

#include "AudioSampleFormat.h"

#include <algorithm>
#include <span>
#include <stdexcept>
#include <string>

namespace {
constexpr size_t kProbeRadius = 32 * 1024;

AudioSampleFormat bitsToFormat(unsigned bits) {
  switch (bits) {
  case 16:
    return AudioSampleFormat::PCM16_LE;
  case 24:
    return AudioSampleFormat::PCM24_LE;
  case 32:
    throw std::runtime_error("32-bit PCM not supported");
  default:
    throw std::runtime_error("Unsupported bits depth per sample");
  }
}
} // namespace

FlacStreamDecoder::FlacStreamDecoder(std::optional<StreamId> streamId,
                                     size_t bufferSize, size_t startOffsetMs)
    : AudioGraphNode(streamId), SourceStreamDecoder(bufferSize, startOffsetMs) {
}

FlacStreamDecoder::~FlacStreamDecoder() { stop(); }

void FlacStreamDecoder::forget() {
  finish();
  if (init() != FLAC__STREAM_DECODER_INIT_STATUS_OK) {
    throw std::runtime_error("FLAC decoder could not be initialised");
  }
  flacInfo.reset();
  seekWindow.clear();
  unread = 0;
  probing = false;
  atEnd = false;
  converted.clear();
}

StreamInfo FlacStreamDecoder::open() {
  check(process_until_end_of_metadata(), "metadata");
  if (!flacInfo) {
    throw std::runtime_error("FLAC stream info is missing");
  }
  if (flacInfo->channels > 2) {
    throw std::runtime_error("FLAC decoder supports mono and stereo audio");
  }
  const auto format = bitsToFormat(flacInfo->bits_per_sample);
  // Probe without moving: libFLAC has read exactly up to here. Without a
  // length, every seek would be clamped to the start.
  setSeekable(flacInfo->total_samples && reposition(sourcePosition()));
  StreamInfo info{.format = {.sampleRate = flacInfo->sample_rate,
                             .channels = flacInfo->channels,
                             .bitsPerSample = flacInfo->bits_per_sample,
                             .sampleFormat = format},
                  .streamType = StreamType::FRAMES,
                  .streamSize = flacInfo->total_samples};
  applyTransport(info);
  return info;
}

bool FlacStreamDecoder::decodeNext() {
  if (atEnd) {
    return false;
  }
  // seek_absolute can deliver the first partial block inside its callback.
  if (converted.empty())
    check(process_single(), "decode");
  if (!converted.empty()) {
    write(converted);
    converted.clear();
  }
  return get_state() != FLAC__STREAM_DECODER_END_OF_STREAM;
}

void FlacStreamDecoder::seekSource(uint64_t frame) {
  // libFLAC reads its way to the target, which a stalled source can hold up:
  // the seek is answered now, and a later one can cut it short.
  answerSeek();
  converted.clear();
  atEnd = flacInfo->total_samples && frame >= flacInfo->total_samples;
  if (atEnd) {
    return;
  }
  const auto state = get_state();
  if (state == FLAC__STREAM_DECODER_SEEK_ERROR ||
      state == FLAC__STREAM_DECODER_ABORTED) {
    check(flush(), "flush");
  }
  seekWindow.clear();
  unread = 0;
  probing = true;
  const bool ok = seek_absolute(frame);
  probing = false;
  check(ok, "seek");
}

::FLAC__StreamDecoderWriteStatus
FlacStreamDecoder::write_callback(const ::FLAC__Frame *frame,
                                  const FLAC__int32 *const buffer[]) {
  try {
    const auto &header = frame->header;
    if (header.channels != flacInfo->channels) {
      throw std::runtime_error("FLAC channel count changed during playback");
    }
    const auto format = bitsToFormat(header.bits_per_sample);
    if (header.channels == 1) {
      interleave({header.sample_rate, 1, header.bits_per_sample, format},
                 buffer, header.blocksize, converted);
    } else {
      converted.resize(sampleSize(format) * header.blocksize * 2);
      convertToFormat(converted.data(), buffer, header.blocksize, format);
    }
    return FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE;
  } catch (...) {
    keepCallbackFailure();
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
}

bool FlacStreamDecoder::positionProbe(uint64_t offset) {
  checkInterrupted();
  const auto begin = sourcePosition() - seekWindow.size();
  if (seekWindow.empty() || offset < begin || offset - begin >= 2 * kProbeRadius) {
    if (!reposition(offset > kProbeRadius ? offset - kProbeRadius : 0))
      return false;
    seekWindow.clear();
  }
  if (offset > sourcePosition()) {
    const auto extra = offset - sourcePosition();
    const auto previous = seekWindow.size();
    seekWindow.resize(previous + extra);
    readExact(seekWindow.data() + previous, extra);
  }
  unread = sourcePosition() - offset;
  return true;
}

size_t FlacStreamDecoder::readInput(FLAC__byte *buffer, size_t bytes) {
  if (unread) {
    checkInterrupted();
    const auto count = std::min(bytes, unread);
    std::copy_n(seekWindow.end() - unread, count, buffer);
    unread -= count;
    return count;
  }
  const auto count = readAvailable(buffer, bytes);
  if (probing) {
    if (seekWindow.size() + count > 3 * kProbeRadius)
      seekWindow.clear();
    seekWindow.insert(seekWindow.end(), buffer, buffer + count);
  }
  return count;
}

::FLAC__StreamDecoderReadStatus
FlacStreamDecoder::read_callback(FLAC__byte buffer[], size_t *bytes) {
  try {
    *bytes = readInput(buffer, *bytes);
    return *bytes ? FLAC__STREAM_DECODER_READ_STATUS_CONTINUE
                  : FLAC__STREAM_DECODER_READ_STATUS_END_OF_STREAM;
  } catch (...) {
    keepCallbackFailure();
    *bytes = 0;
    return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
  }
}

void FlacStreamDecoder::error_callback(
    ::FLAC__StreamDecoderErrorStatus status) {
  if (!callbackFailed()) {
    keepCallbackFailure(std::make_exception_ptr(
        std::runtime_error(std::string("Flac decoder error: ") +
                           FLAC__StreamDecoderErrorStatusString[status])));
  }
}

void FlacStreamDecoder::metadata_callback(
    const ::FLAC__StreamMetadata *metadata) {
  if (metadata->type == FLAC__METADATA_TYPE_STREAMINFO) {
    flacInfo = metadata->data.stream_info;
  }
}

::FLAC__StreamDecoderSeekStatus
FlacStreamDecoder::seek_callback(FLAC__uint64 absolute_byte_offset) {
  try {
    return positionProbe(absolute_byte_offset)
               ? FLAC__STREAM_DECODER_SEEK_STATUS_OK
               : FLAC__STREAM_DECODER_SEEK_STATUS_UNSUPPORTED;
  } catch (...) {
    keepCallbackFailure();
    return FLAC__STREAM_DECODER_SEEK_STATUS_ERROR;
  }
}

::FLAC__StreamDecoderTellStatus
FlacStreamDecoder::tell_callback(FLAC__uint64 *absolute_byte_offset) {
  *absolute_byte_offset = decoderPosition();
  return FLAC__STREAM_DECODER_TELL_STATUS_OK;
}

::FLAC__StreamDecoderLengthStatus
FlacStreamDecoder::length_callback(FLAC__uint64 *stream_length) {
  try {
    *stream_length = sourceLength();
  } catch (...) {
    keepCallbackFailure();
    return FLAC__STREAM_DECODER_LENGTH_STATUS_ERROR;
  }
  return *stream_length ? FLAC__STREAM_DECODER_LENGTH_STATUS_OK
                        : FLAC__STREAM_DECODER_LENGTH_STATUS_ERROR;
}

bool FlacStreamDecoder::eof_callback() {
  try {
    const auto length = sourceLength();
    return length && decoderPosition() >= length;
  } catch (...) {
    return false;
  }
}

void FlacStreamDecoder::check(bool succeeded, const char *operation) {
  rethrowCallbackFailure();
  if (!succeeded) {
    throw std::runtime_error(std::string("FLAC ") + operation +
                             " failed: " + get_state().as_cstring());
  }
}
