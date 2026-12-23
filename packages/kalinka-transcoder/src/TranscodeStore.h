#pragma once

#include "OpenTranscode.h"

#include <expected>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>

/// Why something was not opened.
struct Refusal {
  enum class Reason { Unsupported, Unreadable, Busy };
  Reason reason;
  std::string detail;
};

/// Every open track, by stream id. Thread-safe.
class TranscodeStore {
public:
  /// @param maxRuns How many graphs may exist at once, read or prepared.
  explicit TranscodeStore(unsigned maxRuns) : limit(maxRuns) {}
  ~TranscodeStore();

  /// Takes a track in, with the right to run it once. Nothing is read yet.
  std::expected<std::shared_ptr<OpenTranscode>, Refusal> open(
      const std::string &id, TranscodeRequest request,
      OpenTranscode::OnFailed onFailed = [](const std::string &) {});
  /// Ends one and every run of it; an unknown id is ignored.
  void close(const std::string &id);
  /// Null when @p id is not open.
  std::shared_ptr<OpenTranscode> find(std::string_view id) const;

private:
  RunLimit limit; ///< Before what holds its slots.
  mutable std::mutex mutex;
  std::map<std::string, std::shared_ptr<OpenTranscode>, std::less<>> open_;
};
