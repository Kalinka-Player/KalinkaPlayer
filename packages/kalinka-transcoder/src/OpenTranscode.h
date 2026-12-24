#pragma once

#include "Transcode.h"
#include "TranscodeRequest.h"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <functional>
#include <memory>
#include <mutex>
#include <stop_token>
#include <string>

/// How many graphs may exist at once. Thread-safe; outlives its slots.
class RunLimit {
  struct GiveBack {
    void operator()(RunLimit *limit) const { --limit->running; }
  };

public:
  /// The right to run one graph, given back when it goes.
  using Slot = std::unique_ptr<RunLimit, GiveBack>;

  explicit RunLimit(unsigned most) : most(most) {}
  /// Null when none is left.
  Slot take();

private:
  const unsigned most;
  std::atomic<unsigned> running{0};
};

/// A graph and the slot it occupies.
struct TranscodeRun {
  RunLimit::Slot slot;
  Transcode transcode;
};

/**
 * @brief One track the Core has open, shared by every reader of it.
 *
 * The run that prepare() opened ahead goes to the first reader, and each later
 * one gets a run of its own. Thread-safe.
 */
class OpenTranscode {
public:
  using OnFailed = std::function<void(const std::string &detail)>;

  /// @param slot For the first run, so that what was opened can be read.
  /// @param onFailed Called on the reader's thread when a run breaks off.
  OpenTranscode(TranscodeRequest request, RunLimit &limit, RunLimit::Slot slot,
                OnFailed onFailed);

  /// Has readers wait for the prepare() that is to follow.
  void willPrepare();
  /**
   * @brief Opens the source and holds the graph for the first reader.
   * @throws As Transcode's constructor does; Cancelled once ended.
   */
  TranscodeDescription prepare();
  /**
   * @brief A run from the start of the track; null when too many are running.
   * @throws As Transcode's constructor does; Cancelled when @p stop is
   * requested as it waits for prepare().
   */
  std::unique_ptr<TranscodeRun> run(std::stop_token stop);
  /**
   * @brief Waits for the first reader to take what was prepared.
   * @return Whether it is taken, or the stream ended. When none came within
   * @p timeout, what was prepared is let go.
   */
  bool awaitReader(std::chrono::milliseconds timeout);
  void failed(const std::string &detail) const { onFailed(detail); }
  /// Cuts off every reader and lets go of what was prepared.
  void end();

  const TranscodeRequest request;
  std::stop_token ended() const { return ending.get_token(); }

private:
  RunLimit &limit;
  const OnFailed onFailed;
  std::stop_source ending;
  std::mutex mutex;
  RunLimit::Slot reserved;
  std::unique_ptr<TranscodeRun> prepared;
  bool preparing = false;
  /// Notified as `prepared` and `preparing` change.
  std::condition_variable_any changed;

  RunLimit::Slot takeSlot();
  std::unique_ptr<TranscodeRun> newRun(std::stop_token stop);
};
