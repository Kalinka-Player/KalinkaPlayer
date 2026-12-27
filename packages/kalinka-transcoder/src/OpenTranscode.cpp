#include "OpenTranscode.h"

#include <boost/asio/post.hpp>

#include <stdexcept>
#include <utility>

RunLimit::Slot RunLimit::take() {
  if (available.try_acquire())
    return Slot(this);
  return nullptr;
}

PreparedInput RunLimit::prefetch(const TranscodeRequest &request) {
  std::shared_ptr<RunLimit> slot = take();
  if (!slot)
    return {};
  std::packaged_task<std::unique_ptr<StreamNodes>()> open(
      [request, slot] { return openInput(request); });
  auto nodes = open.get_future();
  boost::asio::post(background, std::move(open));
  return {std::move(slot), std::move(nodes)};
}

void RunLimit::retire(PreparedInput input) {
  if (input.reservation)
    boost::asio::post(background, [retired = std::move(input)] {});
}

OpenTranscode::OpenTranscode(TranscodeRequest request, RunLimit &limit,
                             RunLimit::Slot slot, OnFailed onFailed)
    : request(std::move(request)), limit(limit), onFailed(std::move(onFailed)),
      reserved(std::move(slot)) {}

void OpenTranscode::startPlayback(Playback::Publish publish) {
  std::lock_guard lock(mutex);
  playback = std::make_shared<Playback>(request.occurrence, std::move(publish));
}

void OpenTranscode::offer(uint64_t after, Successor next) {
  std::lock_guard lock(mutex);
  if (!playback || ending.stop_requested())
    return;
  limit.retire(
      playback->offer(after, std::move(next), [this](const auto &item) {
        return limit.prefetch(item);
      }));
}

bool OpenTranscode::releasePrefetch() {
  std::lock_guard lock(mutex);
  if (!playback)
    return false;
  auto input = playback->releasePrefetch();
  if (!input.reservation)
    return false;
  limit.retire(std::move(input));
  return true;
}

void OpenTranscode::pause(bool paused) {
  if (playback)
    playback->pause(paused);
}

void OpenTranscode::willPrepare() {
  std::lock_guard lock(mutex);
  preparing = true;
}

void OpenTranscode::prepareRelay() {
  auto file = std::make_unique<SmbRelay>(request, ended());
  std::lock_guard lock(mutex);
  if (ending.stop_requested())
    throw Transcode::Cancelled{};
  sharedFile = std::move(file);
  changed.notify_all();
}

SmbRelay &OpenTranscode::relay(std::stop_token stop, bool reading) {
  std::unique_lock lock(mutex);
  if (!changed.wait(lock, stop, [this] { return sharedFile != nullptr; }) ||
      ending.stop_requested())
    throw Transcode::Cancelled{};
  if (reading && !fileRead) {
    fileRead = true;
    changed.notify_all();
  }
  return *sharedFile;
}

TranscodeDescription OpenTranscode::prepare() {
  auto run = newRun(ended());
  if (!run)
    throw std::runtime_error("Too many streams are running");
  const auto description = run->transcode.description();
  std::lock_guard lock(mutex);
  if (ending.stop_requested())
    throw Transcode::Cancelled{};
  prepared = std::move(run);
  preparing = false;
  changed.notify_all();
  return description;
}

std::unique_ptr<TranscodeRun> OpenTranscode::run(std::stop_token stop) {
  {
    std::unique_lock lock(mutex);
    if (!changed.wait(lock, stop, [this] { return !preparing; }))
      throw Transcode::Cancelled{};
    if (request.generation && !prepared)
      return nullptr;
    if (prepared) {
      changed.notify_all();
      return std::move(prepared);
    }
  }
  return newRun(std::move(stop));
}

std::unique_ptr<TranscodeRun> OpenTranscode::newRun(std::stop_token stop) {
  auto slot = takeSlot();
  if (!slot)
    return nullptr;
  return std::unique_ptr<TranscodeRun>(
      new TranscodeRun{std::move(slot), {request, std::move(stop), playback}});
}

bool OpenTranscode::awaitReader(std::chrono::milliseconds timeout) {
  std::unique_ptr<TranscodeRun> unread;
  std::unique_lock lock(mutex);
  if (changed.wait_for(
          lock, ended(), timeout,
          [this] { return request.passthrough ? fileRead : !prepared; }) ||
      ending.stop_requested())
    return true;
  unread = std::move(prepared);
  return false;
}

void OpenTranscode::failed(const std::string &detail) {
  if (request.generation)
    end();
  onFailed(detail);
}

void OpenTranscode::end() {
  ending.request_stop();
  releasePrefetch();
  std::unique_ptr<TranscodeRun> unread;
  RunLimit::Slot unused;
  std::lock_guard lock(mutex);
  unread = std::move(prepared);
  if (!request.passthrough)
    unused = std::move(reserved);
}

RunLimit::Slot OpenTranscode::takeSlot() {
  std::lock_guard lock(mutex);
  return reserved ? std::move(reserved) : limit.take();
}
