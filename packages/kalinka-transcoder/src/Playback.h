#pragma once

#include "StreamNodes.h"
#include "TranscodeRequest.h"

#include <condition_variable>
#include <functional>
#include <future>
#include <mutex>
#include <stop_token>

class RunLimit;

/// @brief Holds the reservation until the prefetched decoder is destroyed.
struct PreparedInput {
  std::shared_ptr<RunLimit> reservation;
  std::future<std::unique_ptr<StreamNodes>> nodes;
};

/// @brief Open one independent input, including its decoder.
std::unique_ptr<StreamNodes> openInput(const TranscodeRequest &request);

/// @brief A pending successor, replaceable until the producer takes it.
struct Successor {
  uint64_t occurrence = 0;
  uint64_t revision = 0;
  std::optional<TranscodeRequest> request;
  PreparedInput prepared;
};

/// @brief One immutable crossing on the response's frame clock.
struct Crossing {
  uint64_t after;
  uint64_t occurrence;
  uint64_t frame;
  uint64_t revision;
  std::optional<uint64_t> durationMs;
  std::string error;
  uint64_t inputFrame;
  std::optional<uint64_t> lastStartOffsetMs = {};
};

/// @brief Synchronises ordered Core commands with one HTTP producer.
class Playback {
public:
  using Publish = std::function<void(const Crossing &)>;
  using Prefetch = std::function<PreparedInput(const TranscodeRequest &)>;
  using ReaderPresent = std::function<bool()>;
  Playback(uint64_t occurrence, Publish publish)
      : current(occurrence), publish(std::move(publish)) {}

  /// Only the newest revision for the active occurrence can be consumed.
  PreparedInput offer(uint64_t after, Successor next, const Prefetch &start = {});
  /// Return a speculative reservation without changing the successor decision.
  PreparedInput releasePrefetch();
  /// Suspend production and the successor deadline.
  void pause(bool paused);
  /// Wake on resume or cancellation.
  void wait(std::stop_token stop, const ReaderPresent &present = {});
  /// Commit the next input before the first filter consumes its samples.
  Successor take(std::stop_token stop, const ReaderPresent &present = {});
  /// Publish the committed crossing to the owning control connection.
  void crossed(const Crossing &crossing);

private:
  std::mutex mutex;
  std::condition_variable_any changed;
  bool paused = false;
  uint64_t current;
  uint64_t revision = 0;
  std::optional<Successor> pending;
  const Publish publish;

  void waitForDecision(std::unique_lock<std::mutex> &lock, std::stop_token stop,
                       const ReaderPresent &present, bool needSuccessor);
};
