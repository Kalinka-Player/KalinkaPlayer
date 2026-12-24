#include "OpenTranscode.h"

#include <stdexcept>
#include <utility>

RunLimit::Slot RunLimit::take() {
  Slot slot(this);
  if (++running > most)
    return nullptr;
  return slot;
}

OpenTranscode::OpenTranscode(TranscodeRequest request, RunLimit &limit,
                             RunLimit::Slot slot, OnFailed onFailed)
    : request(std::move(request)), limit(limit), onFailed(std::move(onFailed)),
      reserved(std::move(slot)) {}

void OpenTranscode::willPrepare() {
  std::lock_guard lock(mutex);
  preparing = true;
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
      new TranscodeRun{std::move(slot), {request, std::move(stop)}});
}

bool OpenTranscode::awaitReader(std::chrono::milliseconds timeout) {
  std::unique_ptr<TranscodeRun> unread;
  std::unique_lock lock(mutex);
  if (changed.wait_for(lock, ended(), timeout, [this] { return !prepared; }) ||
      ending.stop_requested())
    return true;
  unread = std::move(prepared);
  return false;
}

void OpenTranscode::end() {
  ending.request_stop();
  std::unique_ptr<TranscodeRun> unread;
  RunLimit::Slot unused;
  std::lock_guard lock(mutex);
  unread = std::move(prepared);
  unused = std::move(reserved);
}

RunLimit::Slot OpenTranscode::takeSlot() {
  std::lock_guard lock(mutex);
  return reserved ? std::move(reserved) : limit.take();
}
