#include "SmbInputNode.h"

#include <spdlog/spdlog.h>

#include <algorithm>
#include <stdexcept>

namespace {
/// The most that is asked for at once: enough for DSD512 while the share takes
/// 180 ms to answer. A seek waits for what is on its way.
constexpr uint64_t kMaxAsked = 1024 * 1024;
constexpr unsigned kMaxFailures = 3;
constexpr auto kRetryDelay = std::chrono::milliseconds(500);

SmbLocation locate(const std::string &uri) {
  auto location = parseSmbUri(uri);
  if (!location)
    throw std::runtime_error("Not a file on an SMB share");
  return std::move(*location);
}
} // namespace

SmbInputNode::SmbInputNode(std::optional<StreamId> id, const std::string &uri,
                           SmbCredentials credentials, size_t readAhead)
    : AudioGraphNode(id), location(locate(uri)),
      credentials(std::move(credentials)),
      ring(std::max(readAhead, SmbFile::kPieceBytes)) {
  setState(StreamState(AudioGraphNodeState::PREPARING));
  worker = std::jthread([this](std::stop_token token) { run(token); });
}

SmbInputNode::~SmbInputNode() {
  worker.request_stop();
  wake.raise();
}

size_t SmbInputNode::read(void *data, size_t bytes) {
  const auto count = ring.read(data, bytes);
  finishIfDrained();
  return count;
}

size_t SmbInputNode::waitForData(std::stop_token token, size_t bytes) {
  const auto count = ring.waitForData(token, bytes);
  finishIfDrained();
  return count;
}

size_t SmbInputNode::waitForDataFor(std::stop_token token,
                                    std::chrono::milliseconds timeout,
                                    size_t bytes) {
  const auto count = ring.waitForDataFor(token, timeout, bytes);
  finishIfDrained();
  return count;
}

size_t SmbInputNode::seekTo(size_t offset) {
  seekSignal.sendValue(offset);
  wake.raise();
  return seekSignal.getResponse(worker.get_stop_token());
}

void SmbInputNode::run(std::stop_token token) {
  try {
    open(token);
    size = file->size();
    setState({AudioGraphNodeState::STREAMING, 0, info()});
    unsigned failures = 0;
    while (!token.stop_requested()) {
      if (seekSignal.getValue())
        answerSeek();
      if (position >= *size) {
        ring.setEof();
        seekSignal.waitValue(token);
        continue;
      }
      // What has been asked for has its place already.
      if (!file || !file->asked()) {
        auto interrupted = combineStopTokens(token, seekSignal.getStopToken());
        ring.waitForSpace(interrupted.get_token(), SmbFile::kPieceBytes);
        if (interrupted.get_token().stop_requested())
          continue;
      }
      try {
        readNext(token);
        failures = 0;
      } catch (const std::runtime_error &error) {
        if (++failures > kMaxFailures)
          throw;
        spdlog::warn("{}; trying again", error.what());
        file.reset();
        wake.waitFor(failures * kRetryDelay);
      }
    }
  } catch (const Stopped &) {
  } catch (const std::exception &error) {
    setState({AudioGraphNodeState::ERROR,
              StreamError{StreamErrorSource::HTTP_STREAM, error.what()}});
  }
  file.reset();
  seekSignal.close(size_t(-1));
  ring.setEof();
}

void SmbInputNode::open(std::stop_token token) {
  file = std::make_unique<SmbFile>(location, credentials, wake,
                                   [this, token] { onWake(token); });
  begunAt = position;
}

void SmbInputNode::readNext(std::stop_token token) {
  if (!file) {
    open(token);
    if (file->size() != *size)
      throw std::runtime_error("The file on the share has changed");
  }
  askAhead();
  const auto piece = file->next();
  ring.write(piece.data(), piece.size());
  position += piece.size();
}

void SmbInputNode::askAhead() {
  // One piece first, then as much as has come: a decoder looking for its place
  // seeks again after the first, and the rest would only hold up the next.
  const auto wanted =
      std::clamp<uint64_t>(position - begunAt, SmbFile::kPieceBytes, kMaxAsked);
  const auto room = std::min<uint64_t>(wanted, ring.capacity() - ring.size());
  auto asked = file->asked();
  while (asked + SmbFile::kPieceBytes <= room && position + asked < *size) {
    file->ask(position + asked);
    asked = file->asked();
  }
}

void SmbInputNode::onWake(std::stop_token token) {
  if (token.stop_requested())
    throw Stopped{};
  if (size && seekSignal.getValue())
    answerSeek();
}

void SmbInputNode::answerSeek() {
  ring.discard();
  ring.resetEof();
  position = std::min<uint64_t>(*seekSignal.getValue(), *size);
  begunAt = position;
  if (file)
    file->forget();
  setState({AudioGraphNodeState::STREAMING, long(position), info()});
  seekSignal.respond(position);
}

void SmbInputNode::finishIfDrained() {
  if (ring.isEof() && ring.empty() &&
      getState().state == AudioGraphNodeState::STREAMING)
    setState(StreamState(AudioGraphNodeState::FINISHED));
}

StreamInfo SmbInputNode::info() const {
  StreamInfo info{};
  info.streamType = StreamType::BYTES;
  info.streamSize = *size;
  return info;
}
