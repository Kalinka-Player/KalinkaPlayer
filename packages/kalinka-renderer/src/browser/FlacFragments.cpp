#include "browser/FlacFragments.h"

#include <algorithm>
#include <array>
#include <stdexcept>
#include <string_view>

namespace {
constexpr unsigned kBits = 24;

constexpr auto kCrc8 = [] {
  std::array<uint8_t, 256> table{};
  for (unsigned i = 0; i < 256; ++i) {
    unsigned c = i;
    for (int k = 0; k < 8; ++k)
      c = c & 0x80 ? (c << 1) ^ 0x07 : c << 1;
    table[i] = uint8_t(c);
  }
  return table;
}();

constexpr auto kCrc16 = [] {
  std::array<uint16_t, 256> table{};
  for (unsigned i = 0; i < 256; ++i) {
    unsigned c = i << 8;
    for (int k = 0; k < 8; ++k)
      c = c & 0x8000 ? (c << 1) ^ 0x8005 : c << 1;
    table[i] = uint16_t(c);
  }
  return table;
}();

/// FLAC's frame header code for @p rate; 0 sends a decoder to STREAMINFO.
uint8_t rateCode(unsigned rate) {
  switch (rate) {
  case 88200:
    return 1;
  case 176400:
    return 2;
  case 192000:
    return 3;
  case 44100:
    return 9;
  case 48000:
    return 10;
  case 96000:
    return 11;
  default:
    return 0;
  }
}

/// Big-endian fields and boxes whose sizes are filled in when they close.
class Writer {
public:
  explicit Writer(std::vector<uint8_t> &out) : out(out) {}
  void u8(unsigned v) { out.push_back(uint8_t(v)); }
  void u16(unsigned v) {
    u8(v >> 8);
    u8(v);
  }
  void u24(uint32_t v) {
    u8(v >> 16);
    u16(v & 0xffff);
  }
  void u32(uint32_t v) {
    u16(v >> 16);
    u16(v & 0xffff);
  }
  void u64(uint64_t v) {
    u32(uint32_t(v >> 32));
    u32(uint32_t(v));
  }
  void zeros(size_t n) { out.insert(out.end(), n, 0); }
  void tag(const char *name) { out.insert(out.end(), name, name + 4); }
  /// A box named @p name around whatever @p body writes.
  template <class Body> void box(const char *name, Body body) {
    const size_t start = out.size();
    u32(0);
    tag(name);
    body();
    const auto size = uint32_t(out.size() - start);
    for (int i = 0; i < 4; ++i)
      out[start + i] = uint8_t(size >> (24 - 8 * i));
  }
  /// A full box: version 0 and @p flags.
  template <class Body> void fullBox(const char *name, uint32_t flags,
                                     Body body) {
    box(name, [&] {
      u32(flags);
      body();
    });
  }
  void matrix() {
    for (uint32_t v : {0x10000u, 0u, 0u, 0u, 0x10000u, 0u, 0u, 0u,
                       0x40000000u})
      u32(v);
  }
  size_t size() const { return out.size(); }

private:
  std::vector<uint8_t> &out;
};

/// FLAC's UTF-8-like coding of a frame number.
void codedNumber(uint64_t n, std::vector<uint8_t> &out) {
  if (n < 0x80) {
    out.push_back(uint8_t(n));
    return;
  }
  unsigned extra = 1;
  while (extra < 6 && n >= (uint64_t(1) << (6 + 5 * extra)))
    ++extra;
  out.push_back(uint8_t((0xff00 >> (extra + 1)) |
                        (n >> (6 * extra))));
  for (unsigned i = extra; i-- > 0;)
    out.push_back(uint8_t(0x80 | ((n >> (6 * i)) & 0x3f)));
}
} // namespace

FlacFragments::FlacFragments(unsigned rate, unsigned channels, uint64_t frames)
    : rate(rate), channels(channels), frames(frames) {
  if (!rate || rate >= (1u << 20) || channels < 1 || channels > 8)
    throw std::invalid_argument("FLAC cannot carry this audio");
}

std::vector<uint8_t> FlacFragments::initialization() const {
  std::vector<uint8_t> out;
  Writer w(out);
  w.box("ftyp", [&] {
    w.tag("isom");
    w.u32(0);
    for (const char *brand : {"isom", "iso5", "iso6", "mp41"})
      w.tag(brand);
  });
  w.box("moov", [&] {
    w.fullBox("mvhd", 0, [&] {
      w.zeros(8);
      w.u32(rate);
      w.u32(0);
      w.u32(0x10000);
      w.u16(0x100);
      w.zeros(10);
      w.matrix();
      w.zeros(24);
      w.u32(2);
    });
    w.box("trak", [&] {
      w.fullBox("tkhd", 7, [&] {
        w.zeros(8);
        w.u32(1);
        w.zeros(4);
        w.u32(0);
        w.zeros(8);
        w.u16(0);
        w.u16(0);
        w.u16(0x100);
        w.u16(0);
        w.matrix();
        w.zeros(8);
      });
      w.box("mdia", [&] {
        w.fullBox("mdhd", 0, [&] {
          w.zeros(8);
          w.u32(rate);
          w.u32(0);
          w.u16(0x55c4); // "und"
          w.u16(0);
        });
        w.fullBox("hdlr", 0, [&] {
          w.u32(0);
          w.tag("soun");
          w.zeros(12);
          for (char c : std::string_view("audio"))
            w.u8(c);
          w.u8(0);
        });
        w.box("minf", [&] {
          w.fullBox("smhd", 0, [&] { w.u32(0); });
          w.box("dinf", [&] {
            w.fullBox("dref", 0, [&] {
              w.u32(1);
              w.fullBox("url ", 1, [] {});
            });
          });
          w.box("stbl", [&] {
            w.fullBox("stsd", 0, [&] {
              w.u32(1);
              w.box("fLaC", [&] {
                w.zeros(6);
                w.u16(1);
                w.zeros(8);
                w.u16(channels);
                w.u16(kBits);
                w.zeros(4);
                // 16.16 fixed point, which holds no rate from 65536 on.
                w.u16(rate <= 0xffff ? rate : 0);
                w.u16(0);
                w.fullBox("dfLa", 0, [&] {
                  w.u8(0x80); // the last metadata block, STREAMINFO
                  w.u24(34);
                  w.u16(kBlock);
                  w.u16(kBlock);
                  w.zeros(6);
                  w.u32(rate << 12 | (channels - 1) << 9 | (kBits - 1) << 4 |
                        uint32_t(frames >> 32 & 0xf));
                  w.u32(uint32_t(frames));
                  w.zeros(16);
                });
              });
            });
            for (const char *empty : {"stts", "stsc", "stco"})
              w.fullBox(empty, 0, [&] { w.u32(0); });
            w.fullBox("stsz", 0, [&] {
              w.u32(0);
              w.u32(0);
            });
          });
        });
      });
    });
    w.box("mvex", [&] {
      w.fullBox("trex", 0, [&] {
        w.u32(1);
        w.u32(1);
        w.u32(kBlock);
        w.u32(0);
        w.u32(0);
      });
    });
  });
  return out;
}

void FlacFragments::flacFrame(uint64_t number, const int32_t *samples,
                              unsigned count, std::vector<uint8_t> &out) const {
  const size_t start = out.size();
  out.push_back(0xff);
  out.push_back(0xf8); // fixed block size
  out.push_back(uint8_t((count == kBlock ? 12 : 7) << 4 | rateCode(rate)));
  out.push_back(uint8_t((channels - 1) << 4 | 6 << 1)); // independent, 24 bits
  codedNumber(number, out);
  if (count != kBlock) {
    out.push_back(uint8_t((count - 1) >> 8));
    out.push_back(uint8_t(count - 1));
  }
  uint8_t crc8 = 0;
  for (size_t i = start; i < out.size(); ++i)
    crc8 = kCrc8[crc8 ^ out[i]];
  out.push_back(crc8);
  for (unsigned c = 0; c < channels; ++c) {
    out.push_back(0x02); // a verbatim subframe, no wasted bits
    for (unsigned i = 0; i < count; ++i) {
      const auto v = uint32_t(samples[size_t(i) * channels + c]);
      out.push_back(uint8_t(v >> 16));
      out.push_back(uint8_t(v >> 8));
      out.push_back(uint8_t(v));
    }
  }
  uint16_t crc16 = 0;
  for (size_t i = start; i < out.size(); ++i)
    crc16 = uint16_t(crc16 << 8) ^ kCrc16[(crc16 >> 8) ^ out[i]];
  out.push_back(uint8_t(crc16 >> 8));
  out.push_back(uint8_t(crc16));
}

std::vector<uint8_t>
FlacFragments::segment(uint64_t first, std::span<const int32_t> samples) const {
  const size_t count = samples.size() / channels;
  if (first % kBlock || samples.size() % channels)
    throw std::invalid_argument("FLAC frames start on a block");
  if (count % kBlock && first + count != frames)
    throw std::invalid_argument("Only the track's last FLAC frame is short");

  std::vector<uint8_t> media;
  std::vector<uint32_t> sizes;
  for (size_t at = 0; at < count; at += kBlock) {
    const size_t before = media.size();
    flacFrame(first / kBlock + at / kBlock, samples.data() + at * channels,
              unsigned(std::min<size_t>(kBlock, count - at)), media);
    sizes.push_back(uint32_t(media.size() - before));
  }

  std::vector<uint8_t> out;
  Writer w(out);
  w.box("moof", [&] {
    w.fullBox("mfhd", 0, [&] { w.u32(uint32_t(first / kBlock + 1)); });
    w.box("traf", [&] {
      // Data offsets from the moof; every sample stands alone.
      w.fullBox("tfhd", 0x020020, [&] {
        w.u32(1);
        w.u32(0x02000000);
      });
      w.box("tfdt", [&] {
        w.u32(0x01000000);
        w.u64(first);
      });
      // The data offset, filled in once the moof's size is known.
      w.fullBox("trun", 0x000301, [&] {
        w.u32(uint32_t(sizes.size()));
        w.u32(0);
        for (size_t i = 0; i < sizes.size(); ++i) {
          w.u32(uint32_t(std::min<size_t>(kBlock, count - i * kBlock)));
          w.u32(sizes[i]);
        }
      });
    });
  });
  const auto offset = uint32_t(out.size() + 8);
  const size_t trunOffsetAt = out.size() - sizes.size() * 8 - 4;
  for (int i = 0; i < 4; ++i)
    out[trunOffsetAt + i] = uint8_t(offset >> (24 - 8 * i));
  w.box("mdat", [&] { out.insert(out.end(), media.begin(), media.end()); });
  return out;
}
