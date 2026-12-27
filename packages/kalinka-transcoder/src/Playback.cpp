#include "Playback.h"

#include "Transcode.h"

#include <chrono>
#include <stdexcept>
#include <utility>

PreparedInput Playback::offer(uint64_t after, Successor next,
                              const Prefetch &start) {
  std::optional<Successor> retired;
  {
    std::lock_guard lock(mutex);
    if (after != current || next.revision <= revision)
      return {};
    if (next.request && start)
      next.prepared = start(*next.request);
    revision = next.revision;
    retired = std::exchange(pending, std::move(next));
  }
  changed.notify_all();
  return retired ? std::move(retired->prepared) : PreparedInput{};
}

PreparedInput Playback::releasePrefetch() {
  std::lock_guard lock(mutex);
  return pending ? std::move(pending->prepared) : PreparedInput{};
}

void Playback::pause(bool value) {
  std::lock_guard lock(mutex);
  paused = value;
  changed.notify_all();
}

void Playback::wait(std::stop_token stop, const ReaderPresent &present) {
  std::unique_lock lock(mutex);
  waitForDecision(lock, stop, present, false);
}

void Playback::waitForDecision(std::unique_lock<std::mutex> &lock,
                               std::stop_token stop,
                               const ReaderPresent &present,
                               bool needSuccessor) {
  using namespace std::chrono_literals;
  using Clock = std::chrono::steady_clock;
  auto remaining = Clock::duration(20s);
  while (!stop.stop_requested()) {
    if (!paused && (!needSuccessor || pending))
      return;
    if (present && !present())
      throw std::runtime_error("The audio reader disconnected");
    if (remaining <= Clock::duration::zero())
      throw std::runtime_error("No successor decision from Core");
    const bool held = paused;
    const auto before = Clock::now();
    const auto interval = std::min(remaining, Clock::duration(250ms));
    changed.wait_for(lock, stop, interval, [this, held] {
      return paused != held || (!paused && pending.has_value());
    });
    if (!held)
      remaining -= Clock::now() - before;
  }
  throw Transcode::Cancelled{};
}

Successor Playback::take(std::stop_token stop, const ReaderPresent &present) {
  std::unique_lock lock(mutex);
  waitForDecision(lock, stop, present, true);
  auto next = std::move(*pending);
  pending.reset();
  current = next.occurrence;
  return next;
}

void Playback::crossed(const Crossing &crossing) { publish(crossing); }
