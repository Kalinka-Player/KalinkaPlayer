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

TranscodeStore::~TranscodeStore() {
  for (const auto &[id, transcode] : open_)
    transcode->end();
}

std::expected<std::shared_ptr<OpenTranscode>, Refusal>
TranscodeStore::open(const std::string &id, TranscodeRequest request,
                     OpenTranscode::OnFailed onFailed) {
  using enum Refusal::Reason;
  if (!usableId(id))
    return std::unexpected(Refusal{Unsupported, "Unusable stream id"});
  std::lock_guard lock(mutex);
  if (open_.contains(id))
    return std::unexpected(Refusal{Unsupported, "This stream is already open"});
  if (open_.size() >= kMaxOpen)
    return std::unexpected(Refusal{Busy, "Too many streams are open"});
  auto slot = limit.take();
  if (!slot && (request.generation || request.passthrough)) {
    for (const auto &[key, stream] : open_)
      if (stream->releasePrefetch())
        break;
    slot = limit.take();
  }
  if (!slot)
    return std::unexpected(Refusal{Busy, "Too many streams are open"});
  return open_
      .emplace(id, std::make_shared<OpenTranscode>(std::move(request), limit,
                                                   std::move(slot),
                                                   std::move(onFailed)))
      .first->second;
}

void TranscodeStore::close(const std::string &id,
                           const std::shared_ptr<OpenTranscode> &owner) {
  std::shared_ptr<OpenTranscode> closed;
  {
    std::lock_guard lock(mutex);
    if (const auto at = open_.find(id);
        at != open_.end() && (!owner || owner == at->second))
      closed = std::move(open_.extract(at).mapped());
  }
  if (closed)
    closed->end();
}

std::shared_ptr<OpenTranscode> TranscodeStore::find(std::string_view id) const {
  std::lock_guard lock(mutex);
  const auto at = open_.find(id);
  return at == open_.end() ? nullptr : at->second;
}
