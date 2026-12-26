#pragma once

#include "SmbRelay.h"
#include "Transcode.h"
#include "TranscodeRequest.h"

#include <boost/asio/thread_pool.hpp>

#include <chrono>
#include <condition_variable>
#include <functional>
#include <memory>
#include <mutex>
#include <semaphore>
#include <stop_token>
#include <string>

/// How many graphs may exist at once. Thread-safe; outlives its slots.
class RunLimit {
  struct GiveBack {
    void operator()(RunLimit *limit) const { limit->available.release(); }
  };

public:
  /// The right to run one graph, given back when it goes.
  using Slot = std::unique_ptr<RunLimit, GiveBack>;

  explicit RunLimit(unsigned most) : available(most) {}
  /// Null when none is left.
  Slot take();
  /// Reserve before queueing work so the resource limit bounds the queue too.
  PreparedInput prefetch(const TranscodeRequest &request);
  /// Tear down the decoder off the control thread.
  void retire(PreparedInput input);

private:
  std::counting_semaphore<> available;
  boost::asio::thread_pool background{1};
};

/// A graph and the slot it occupies.
struct TranscodeRun {
  RunLimit::Slot slot;
  Transcode transcode;
};

/// @brief A reserved conversion with one reader per playback generation.
class OpenTranscode {
public:
  using OnFailed = std::function<void(const std::string &detail)>;

  /// @param slot For the first run, so that what was opened can be read.
  /// @param onFailed Called on the reader's thread when a run breaks off.
  OpenTranscode(TranscodeRequest request, RunLimit &limit, RunLimit::Slot slot,
                OnFailed onFailed);

  /// Bind the control connection before preparing the first decoder.
  void startPlayback(Playback::Publish publish);
  /// Prefetch only if an additional decoder slot is free.
  void offer(uint64_t after, Successor next);
  /// Reclaim one decoder slot without cancelling playback.
  bool releasePrefetch();
  /// Hold the producer without discarding previously buffered music.
  void pause(bool paused);

  /// Has readers wait for the prepare() that is to follow.
  void willPrepare();
  /**
   * @brief Opens the source and holds the graph for the first reader.
   * @throws As Transcode's constructor does; Cancelled once ended.
   */
  TranscodeDescription prepare();
  /// Open the original file instead of preparing a decoding graph.
  void prepareRelay();
  /// Wait for the shared file. Its slot remains held through the last request.
  SmbRelay &relay(std::stop_token stop, bool reading);
  /**
   * @brief Claim the prepared graph. Only independent jobs allow a fresh run.
   * @return Null for a duplicate playback reader or a job at capacity.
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
  void failed(const std::string &detail);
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
  std::unique_ptr<SmbRelay> sharedFile;
  bool fileRead = false;
  std::unique_ptr<TranscodeRun> prepared;
  std::shared_ptr<Playback> playback;
  bool preparing = false;
  /// Notified as `prepared` and `preparing` change.
  std::condition_variable_any changed;

  RunLimit::Slot takeSlot();
  std::unique_ptr<TranscodeRun> newRun(std::stop_token stop);
};
