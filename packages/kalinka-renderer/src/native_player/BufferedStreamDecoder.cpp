#include "BufferedStreamDecoder.h"

#include <algorithm>
#include <limits>
#include <stdexcept>
#include <utility>

BufferedStreamDecoder::BufferedStreamDecoder(size_t bufferSize,
                                             size_t startOffsetMs)
    : buffer(bufferSize), startOffsetMs(startOffsetMs) {}

void BufferedStreamDecoder::start(std::optional<FrameRange> frames) {
  range = frames;
  info = {};
  startFrame = bytesRead = bytesWritten = 0;
  frameBytes = 0;
  seekSignal.reopen();
  ready.reopen();
  buffer.discard();
  buffer.resetEof();
  setState(StreamState{AudioGraphNodeState::PREPARING});
  worker = std::jthread([this](std::stop_token token) { run(token); });
}

void BufferedStreamDecoder::stop() {
  if (worker.joinable()) {
    worker.request_stop();
    worker.join();
  }
}

void BufferedStreamDecoder::checkInterrupted() const {
  if (workerToken.stop_requested() || seekSignal.getValue())
    throw Interrupted{};
}

std::optional<long> BufferedStreamDecoder::streamReadPosition() const {
  const auto width = frameBytes.load();
  return startFrame.load() + (width ? bytesRead.load() / width : 0);
}

void BufferedStreamDecoder::finishIfDrained() {
  updateState([this](const StreamState &state) -> std::optional<StreamState> {
    if (state.state != AudioGraphNodeState::STREAMING || !buffer.isEof() ||
        buffer.size())
      return std::nullopt;
    // A reader that has just drained the buffer may not have counted it yet.
    return StreamState{AudioGraphNodeState::FINISHED,
                       startFrame + bytesWritten / long(frameBytes),
                       state.streamInfo};
  });
}

size_t BufferedStreamDecoder::read(void *dest, size_t size) {
  const auto width = frameBytes.load();
  if (!width)
    return 0;
  // A partial frame would misalign the sink's channels or DoP markers.
  size = std::min(size, buffer.size());
  const auto count = buffer.read(dest, size - size % width);
  bytesRead += count;
  finishIfDrained();
  return count;
}

size_t BufferedStreamDecoder::waitForData(std::stop_token token, size_t size) {
  auto combined = combineStopTokens(token, seekSignal.getStopToken());
  const auto count = buffer.waitForData(combined.get_token(), size);
  finishIfDrained();
  return count;
}

size_t BufferedStreamDecoder::waitForDataFor(std::stop_token token,
                                             std::chrono::milliseconds timeout,
                                             size_t size) {
  auto combined = combineStopTokens(token, seekSignal.getStopToken());
  const auto count = buffer.waitForDataFor(combined.get_token(), timeout, size);
  finishIfDrained();
  return count;
}

size_t BufferedStreamDecoder::seekTo(size_t frame) {
  if (!worker.joinable() || getState().state == AudioGraphNodeState::ERROR ||
      seekSignal.getValue())
    return size_t(-1);
  auto token = worker.get_stop_token();
  if (!ready.waitValue(token).value_or(false) || !canSeek())
    return size_t(-1);
  seekSignal.sendValue(frame);
  return seekSignal.getResponse(token);
}

void BufferedStreamDecoder::write(std::span<const uint8_t> frames) {
  if (range) {
    const auto count =
        std::min<uint64_t>(frames.size() / frameBytes, remainingFrames);
    frames = frames.first(count * frameBytes);
    remainingFrames -= count;
  }
  auto combined = interruption();
  size_t written = 0;
  while (written < frames.size()) {
    auto space = buffer.waitForSpace(combined.get_token(), frameBytes);
    if (combined.get_token().stop_requested())
      throw Interrupted{};
    space -= space % frameBytes;
    const auto count = buffer.write(frames.data() + written,
                                    std::min(space, frames.size() - written));
    written += count;
    bytesWritten += count;
  }
}

void BufferedStreamDecoder::prepare() {
  info = open();
  frameBytes = info.format.channels * sampleSize(info.format.sampleFormat);
  if (!frameBytes || !info.format.sampleRate)
    throw std::runtime_error(name() + " header describes no audio format");
  if (frameBytes > buffer.capacity())
    throw std::runtime_error(name() + " buffer is smaller than one frame");
  // Writers and readers only transfer whole frames. A reserve wait clamped
  // to an unaligned capacity would otherwise ask for bytes we can never fill.
  buffer.setCapacity(buffer.capacity() - buffer.capacity() % frameBytes);
  if (range) {
    if (range->start >= range->end || range->end > info.streamSize ||
        range->sampleRate != info.format.sampleRate || !canSeek())
      throw std::runtime_error(name() + " invalid track frame range");
    info.streamSize = range->end - range->start;
    remainingFrames = info.streamSize;
  }
  if (!startOffsetMs && (!range || !range->start))
    return;
  if (!canSeek())
    throw std::runtime_error(name() +
                             " start offset requires a seekable stream");
  if (startOffsetMs >
      std::numeric_limits<uint64_t>::max() / info.format.sampleRate)
    throw std::runtime_error(name() + " start offset is too large");
  const auto frame = uint64_t(startOffsetMs) * info.format.sampleRate / 1000;
  if (frame >= info.streamSize)
    throw std::runtime_error(name() + " start offset is past the end");
  positionAt(frame);
}

void BufferedStreamDecoder::positionAt(size_t frame) {
  startFrame = frame;
  if (range) {
    remainingFrames = info.streamSize - frame;
    if (!remainingFrames)
      return;
    frame += range->start;
  }
  seekSource(frame);
}

void BufferedStreamDecoder::seek(size_t frame) {
  frame = std::min(frame, size_t(info.streamSize));
  setState(StreamState{AudioGraphNodeState::PREPARING});
  buffer.discard();
  buffer.resetEof();
  bytesRead = bytesWritten = 0;
  seeking = frame;
  positionAt(frame);
  setState({AudioGraphNodeState::STREAMING, long(frame), info});
  answerSeek();
}

void BufferedStreamDecoder::answerSeek() {
  if (seeking) {
    seekSignal.respond(*std::exchange(seeking, std::nullopt));
  }
}

void BufferedStreamDecoder::run(std::stop_token token) {
  workerToken = token;
  try {
    prepare();
    setState({AudioGraphNodeState::STREAMING, *streamReadPosition(), info});
    ready.sendValue(true);
    while (!token.stop_requested()) {
      try {
        if (auto target = seekSignal.getValue())
          seek(*target);
        if (buffer.isEof())
          seekSignal.waitValue(token);
        else if ((range && !remainingFrames) || !decodeNext()) {
          if (range && remainingFrames)
            throw std::runtime_error(name() +
                                     " ended before the track boundary");
          buffer.setEof();
          // A buffer already drained has no reader left to notice the end.
          finishIfDrained();
        }
      } catch (const Interrupted &) {
      }
    }
  } catch (const Interrupted &) {
  } catch (const SourceFailed &failed) {
    if (!token.stop_requested())
      setState({AudioGraphNodeState::ERROR, failed.error});
  } catch (const std::exception &error) {
    if (!token.stop_requested())
      setState({AudioGraphNodeState::ERROR,
                StreamError{StreamErrorSource::DECODER, error.what()}});
  }
  close();
  seekSignal.close(size_t(-1));
  ready.close(false);
  buffer.setEof();
  // Stopped by its owner, not by the source: an error must stay visible.
  if (token.stop_requested() &&
      getState().state != AudioGraphNodeState::ERROR)
    setState(StreamState(AudioGraphNodeState::STOPPED));
}
