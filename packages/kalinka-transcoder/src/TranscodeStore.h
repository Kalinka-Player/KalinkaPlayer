#pragma once

#include "TranscodeRequest.h"

#include <expected>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <stop_token>
#include <string>
#include <string_view>

/// One open transcode, shared by every run of it.
struct OpenTranscode {
  explicit OpenTranscode(TranscodeRequest request)
      : request(std::move(request)) {}

  const TranscodeRequest request;
  /// Stopped when the transcode is closed.
  std::stop_source ended;
};

/// What the Core has open, by transcode id. Thread-safe.
class TranscodeStore {
public:
  ~TranscodeStore() { clear(); }

  /// @return Nothing, or why it was not opened.
  std::expected<void, std::string> open(const std::string &id,
                                        TranscodeRequest request);
  /// Closes one, ending every run of it; an unknown id is ignored.
  void close(const std::string &id);
  void clear();
  /// Null when @p id is not open.
  std::shared_ptr<const OpenTranscode> find(std::string_view id) const;

private:
  mutable std::mutex mutex;
  std::map<std::string, std::shared_ptr<OpenTranscode>, std::less<>> open_;
};
