#include "TranscodeStore.h"

#include <algorithm>
#include <utility>

namespace {
constexpr size_t kMinId = 16;
constexpr size_t kMaxId = 64;
constexpr size_t kMaxOpen = 1024;

bool usableId(std::string_view id) {
  return id.size() >= kMinId && id.size() <= kMaxId &&
         std::ranges::all_of(id, [](char c) {
           return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
                  (c >= '0' && c <= '9') || c == '-' || c == '_';
         });
}
} // namespace

std::expected<void, std::string>
TranscodeStore::open(const std::string &id, TranscodeRequest request) {
  if (!usableId(id))
    return std::unexpected("Unusable transcode id");
  std::lock_guard lock(mutex);
  if (open_.contains(id))
    return std::unexpected("This transcode is already open");
  if (open_.size() >= kMaxOpen)
    return std::unexpected("Too many transcodes are open");
  open_.emplace(id, std::make_shared<OpenTranscode>(std::move(request)));
  return {};
}

void TranscodeStore::close(const std::string &id) {
  std::shared_ptr<OpenTranscode> closed;
  {
    std::lock_guard lock(mutex);
    if (const auto at = open_.find(id); at != open_.end())
      closed = std::move(open_.extract(at).mapped());
  }
  if (closed)
    closed->ended.request_stop();
}

void TranscodeStore::clear() {
  decltype(open_) closed;
  {
    std::lock_guard lock(mutex);
    closed.swap(open_);
  }
  for (const auto &[id, transcode] : closed)
    transcode->ended.request_stop();
}

std::shared_ptr<const OpenTranscode>
TranscodeStore::find(std::string_view id) const {
  std::lock_guard lock(mutex);
  const auto at = open_.find(id);
  return at == open_.end() ? nullptr : at->second;
}
