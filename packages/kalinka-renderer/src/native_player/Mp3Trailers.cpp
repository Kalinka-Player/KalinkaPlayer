#include "Mp3Trailers.h"

#include <algorithm>
#include <array>
#include <charconv>
#include <numeric>
#include <stdexcept>
#include <string>
#include <string_view>

namespace mp3 {
namespace {
using View = std::string_view;

constexpr size_t frameRoom = 3 * 1024;
constexpr size_t overlap = 2 * frameRoom;

uint32_t little32(View data, size_t at) {
  uint32_t value = 0;
  for (size_t i = 0; i < 4; ++i)
    value |= uint32_t(uint8_t(data[at + i])) << (8 * i);
  return value;
}

bool marker(View data, size_t fromEnd, View name) {
  return data.size() >= fromEnd &&
         data.substr(data.size() - fromEnd).starts_with(name);
}

/// A sliding window over the last bytes of the remaining file.
class Suffix {
public:
  Suffix(const ReadAt &readAt, FrameEnd &frameEnd, uint64_t audioStart)
      : audioStart(audioStart), readAt(readAt), frameEnd(frameEnd) {}

  const uint64_t audioStart;

  bool open(uint64_t size) {
    limit = size;
    begin = size - std::min<uint64_t>(size, window.size());
    return readAt(begin, std::span(window).first(size - begin));
  }

  /// Invalidates the previous view on a cache miss.
  View before(uint64_t end) {
    // Each backwards step needs fresh bytes beyond the overlapping frames.
    if (end > limit || end < begin ||
        (begin && end - begin <= overlap + frameRoom)) {
      if (!open(end))
        throw std::runtime_error("Cannot seek to MP3 trailer");
    }
    return {reinterpret_cast<const char *>(window.data()), size_t(end - begin)};
  }

  /// End of the last complete sequence of MPEG frames, or zero if none.
  size_t audioBytes(View tail) const {
    const auto skip = audioStart - std::min(audioStart, begin);
    if (skip >= tail.size())
      return 0;
    tail.remove_prefix(skip);
    const auto bytes =
        frameEnd({reinterpret_cast<const uint8_t *>(tail.data()), tail.size()},
                 begin <= audioStart);
    return bytes ? skip + bytes : 0;
  }

private:
  const ReadAt &readAt;
  FrameEnd &frameEnd;
  std::array<uint8_t, 16 * 1024> window;
  uint64_t begin = 0, limit = 0;
};

uint32_t id3Size(View header) {
  if (header.size() < 10 || header[3] < 2 || header[3] > 4 ||
      uint8_t(header[4]) == 0xff || (header[5] & (0xff >> header[3])))
    return 0;
  uint32_t size = 0;
  for (uint8_t byte : header.substr(6, 4)) {
    if (byte & 0x80)
      return 0;
    size = (size << 7) | byte;
  }
  return size + ((header[5] & 0x10) ? 20 : 10);
}

uint64_t id3WithFooter(Suffix &input, uint64_t end, View footer) {
  const auto size = id3Size(footer);
  if (!(footer[5] & 0x10) || size < 20 || size > end)
    return 0;
  const auto header = "ID3" + std::string(footer.substr(3));
  return input.before(end - size + 10).ends_with(header) ? size : 0;
}

bool validFirstItem(Suffix &input, uint64_t begin, uint32_t bytes,
                    uint32_t items) {
  constexpr size_t maxPrefix = 8 + 255 + 1;
  const auto count = std::min<size_t>(maxPrefix, bytes);
  const auto prefix = input.before(begin + count);
  const auto item = prefix.substr(prefix.size() - count);
  const auto keyEnd = item.find('\0', 8);
  if (keyEnd == View::npos || keyEnd < 10 || little32(item, 4) > 7)
    return false;
  for (uint8_t ch : item.substr(8, keyEnd - 8))
    if (ch < 32 || ch > 126)
      return false;
  const auto size = keyEnd + 1 + uint64_t(little32(item, 0));
  return items == 1 ? size == bytes : size + 11 * (items - 1) <= bytes;
}

uint64_t ape(Suffix &input, uint64_t end, View footer) {
  const auto version = little32(footer, 8);
  const uint64_t size = little32(footer, 12);
  const auto items = little32(footer, 16);
  const auto flags = little32(footer, 20);
  if ((version != 1000 && version != 2000) || size < 32 || size > end ||
      items > (size - 32) / 11 || (flags & 0x60000000u))
    return 0;
  // APE counts its footer but excludes its optional header.
  if (!(flags & 0x80000000u)) {
    if (!items)
      return size == 32 ? size : 0;
    return validFirstItem(input, end - size, size - 32, items) ? size : 0;
  }
  if (version != 2000 || end - size < 32)
    return 0;
  std::string header(footer);
  header[23] |= 0x20;
  return input.before(end - size).ends_with(header) ? size + 32 : 0;
}

uint64_t lyrics(Suffix &input, uint64_t end, View tail) {
  constexpr View start = "LYRICSBEGIN";
  if (tail.ends_with("LYRICSEND")) {
    const auto at = tail.rfind(start);
    if (at == View::npos || tail.size() - at > 5100 + start.size() + 9 ||
        tail.substr(at).find('\xff') != View::npos)
      return 0;
    return tail.size() - at;
  }
  if (tail.size() < 15 || !tail.ends_with("LYRICS200"))
    return 0;
  const auto digits = tail.substr(tail.size() - 15, 6);
  unsigned size = 0;
  const auto last = digits.data() + digits.size();
  const auto result = std::from_chars(digits.data(), last, size);
  if (result.ec != std::errc{} || result.ptr != last || size < start.size() ||
      size + 15 > end)
    return 0;
  return input.before(end - size - 15 + start.size()).ends_with(start)
             ? size + 15
             : 0;
}

// Layout per Scott Thomas Haug, id3lib doc/musicmatch.txt.
uint64_t musicMatch(Suffix &input, uint64_t end, View tail) {
  constexpr View sync("18273645\0\0", 10);
  if (tail.size() < 68)
    return 0;
  const auto footer = tail.substr(tail.size() - 48);
  if (footer.substr(19, 13).find_first_not_of(' ') != View::npos ||
      footer.substr(36).find_first_not_of(' ') != View::npos)
    return 0;
  const auto offsets = tail.substr(tail.size() - 68, 20);
  const uint64_t first = little32(offsets, 0);
  const uint64_t unused = little32(offsets, 8);
  if (little32(offsets, 4) != first + 4 || unused < first + 8 ||
      little32(offsets, 12) != unused + 4 ||
      little32(offsets, 16) != unused + 260)
    return 0;
  // Editing the leading tags shifts all five offsets equally.
  const auto picture = unused - first - 8;
  for (const auto metadata : {7868u, 7936u, 8004u, 8132u}) {
    const auto version = metadata + 256 + 68;
    if (!marker(tail, version, sync) ||
        !marker(tail, version - 20, footer.substr(32, 4)))
      continue;
    const auto bytes = version + picture + 12;
    if (bytes > end)
      return 0;
    const auto prefix = input.before(end - bytes + 8);
    if (little32(prefix, prefix.size() - 4) != picture)
      return 0;
    return bytes + (marker(prefix, 256 + 8, sync) ? 256 : 0);
  }
  return 0;
}

/// A fixed-size tag or footer followed only by padding.
std::optional<size_t> block(View tail, size_t used, size_t size, View name) {
  if (tail.size() < size)
    return std::nullopt;
  const auto first = used - std::min(used, size);
  const auto at = tail.substr(first).rfind(name, tail.size() - size - first);
  if (at == View::npos)
    return std::nullopt;
  return first + at;
}

/// A fixed marker may belong to the payload of a larger ID3 tag.
struct TagBoundary {
  uint64_t used;
  uint64_t end;
  uint64_t beforeFixed;

  bool matches(uint64_t start, uint32_t size) const {
    return (size <= end - start && start + size >= used) ||
           (beforeFixed && size == beforeFixed - start);
  }
};

uint64_t footerlessId3(View tail, size_t frames, uint64_t begin,
                       TagBoundary boundary) {
  auto at = tail.find("ID3", frames);
  while (at != View::npos) {
    const auto header = tail.substr(at);
    const auto size = id3Size(header);
    const auto start = begin + at;
    if (size && !(header[5] & 0x10) && boundary.matches(start, size))
      return boundary.end - start;
    at = tail.find("ID3", at + 1);
  }
  return 0;
}

uint64_t findLargeId3(Suffix &input, uint64_t high, TagBoundary boundary) {
  auto low = input.audioStart;
  while (low < high) {
    const auto cursor = high - low <= overlap ? high : std::midpoint(low, high);
    const auto tail = input.before(cursor);
    const auto begin = cursor - tail.size();
    const auto frames = input.audioBytes(tail);
    if (const auto size = footerlessId3(tail, frames, begin, boundary))
      return size;
    if (frames)
      low = cursor;
    else if (begin)
      high = begin + overlap;
    else
      break;
  }
  return 0;
}

/// A tentative fixed tag can be reconsidered on the next backwards step.
struct Trailer {
  uint64_t size = 0;
  enum { Other, Id3v1, Mgix } kind = Other;
};

Trailer trailer(Suffix &input, uint64_t end, Trailer previous) {
  auto cursor = end;
  auto tail = input.before(cursor);
  auto used = tail.find_last_not_of('\0') + 1;
  while (cursor > tail.size() && used < overlap) {
    // Retain room for a whole frame even when its payload ends in zeros.
    cursor = cursor - tail.size() + overlap + frameRoom;
    tail = input.before(cursor);
    used = tail.find_last_not_of('\0') + 1;
  }
  const auto begin = cursor - tail.size();
  const auto frames = input.audioBytes(tail);
  if (frames) {
    const auto rest = tail.substr(frames);
    if (used <= frames ||
        (used <= frames + 128 && rest.size() >= 128 &&
         (rest.starts_with("TAG") || rest.starts_with("MGIX"))))
      return {end - (begin + frames)};
  }

  const auto padded = [end](uint64_t tagEnd, uint64_t size) {
    return Trailer{size ? end - tagEnd + size : 0};
  };
  if (const auto at = block(tail, used, 32, "APETAGEX")) {
    const auto tagEnd = begin + *at + 32;
    return padded(tagEnd, ape(input, tagEnd, tail.substr(*at, 32)));
  }
  if (const auto at = block(tail, used, 10, "3DI")) {
    const auto tagEnd = begin + *at + 10;
    return padded(tagEnd, id3WithFooter(input, tagEnd, tail.substr(*at, 10)));
  }
  const auto data = tail.substr(0, used);
  const auto tagEnd = begin + used;
  if (data.ends_with("LYRICSEND") || data.ends_with("LYRICS200"))
    return padded(tagEnd, lyrics(input, tagEnd, data));
  if (marker(data, 48, "Brava Software Inc."))
    return padded(tagEnd, musicMatch(input, tagEnd, input.before(tagEnd)));
  const TagBoundary boundary{
      tagEnd, end, previous.kind == Trailer::Other ? 0 : end + previous.size};
  if (const auto size = footerlessId3(tail, frames, begin, boundary))
    return {size};
  const auto id3 = block(tail, used, 128, "TAG");
  const auto mgix = block(tail, used, 128, "MGIX");
  if (previous.kind == Trailer::Id3v1 && marker(tail, 227, "TAG+")) {
    // Prefer a tag outside the audio when TAG+ would cut a complete frame.
    const auto fixed = std::max(id3, mgix);
    if (tail.size() - 227 >= frames || !fixed || *fixed < frames)
      return {227};
  }
  if (mgix > id3)
    return {end - (begin + *mgix), Trailer::Mgix};
  if (id3)
    return {end - (begin + *id3), Trailer::Id3v1};
  if (frames || !begin)
    return {};
  return {findLargeId3(input, begin + overlap, boundary)};
}
} // namespace

std::optional<uint64_t> audioEnd(uint64_t fileSize,
                                 std::span<const uint8_t> prefix,
                                 const ReadAt &readAt, FrameEnd &frameEnd) {
  const View head(reinterpret_cast<const char *>(prefix.data()), prefix.size());
  const auto start = head.starts_with("ID3") ? id3Size(head) : 0;
  Suffix input(readAt, frameEnd, start);
  if (!input.open(fileSize))
    return std::nullopt;
  auto end = fileSize;
  Trailer previous;
  while (end > start) {
    previous = trailer(input, end, previous);
    if (!previous.size || previous.size > end - start)
      break;
    end -= previous.size;
  }
  return end;
}
} // namespace mp3
