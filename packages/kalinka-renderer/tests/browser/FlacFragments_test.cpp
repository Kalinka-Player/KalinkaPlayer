#include "browser/FlacFragments.h"

#include "FlacFrameDecoder.h"
#include "FragmentedMp4.h"

#include <gtest/gtest.h>

#include <cstring>
#include <random>
#include <stdexcept>
#include <vector>

namespace {
constexpr unsigned kBlock = FlacFragments::kBlock;

/// Interleaved stereo 24-bit values, full scale included.
std::vector<int32_t> samples(size_t frames, uint64_t first = 0) {
  std::mt19937 random(unsigned(first) + 11);
  std::vector<int32_t> out(frames * 2);
  for (auto &s : out)
    s = int32_t(random() % (1u << 24)) - (1 << 23);
  if (frames) {
    out[0] = -(1 << 23);
    out[1] = (1 << 23) - 1;
  }
  return out;
}

/// Decodes every FLAC frame of @p segment back to interleaved values.
std::vector<int32_t> decoded(const FragmentedMp4 &track,
                             const std::vector<uint8_t> &segment,
                             uint64_t &time) {
  FlacFrameDecoder decoder(track.track.config);
  EXPECT_EQ(decoder.format().sampleFormat, PCM24_LE);
  const auto fragments = track.parseSegments(segment);
  EXPECT_EQ(fragments.size(), 1u);
  time = fragments.at(0).time;
  std::vector<int32_t> out;
  size_t at = 0;
  for (size_t i = 0; i < fragments[0].sizes.size(); ++i) {
    const auto pcm = decoder.decode(
        std::span(fragments[0].data).subspan(at, fragments[0].sizes[i]));
    at += fragments[0].sizes[i];
    EXPECT_EQ(pcm.size(), fragments[0].durations[i] * 2 * 4);
    // PCM24_LE leaves each sample's top byte clear.
    for (size_t b = 0; b < pcm.size(); b += 4) {
      uint32_t v;
      std::memcpy(&v, pcm.data() + b, 4);
      out.push_back(int32_t(v << 8) >> 8);
    }
  }
  return out;
}
} // namespace

TEST(FlacFragments, InitializationDescribesTheTrack) {
  const FlacFragments writer(88200, 2, 1234567);
  const auto track = FragmentedMp4::parseInitialization(writer.initialization());
  EXPECT_EQ(track.track.codec, mp4::AudioTrack::Codec::FLAC);
  EXPECT_EQ(track.track.timescale, 88200u);
  EXPECT_EQ(track.defaultDuration, kBlock);
  const FlacFrameDecoder decoder(track.track.config);
  EXPECT_EQ(decoder.format().sampleRate, 88200u);
  EXPECT_EQ(decoder.format().channels, 2u);
  EXPECT_EQ(decoder.format().bitsPerSample, 24u);
  uint64_t total = 0;
  for (size_t i = 13; i < 18; ++i)
    total = total << 8 | track.track.config.at(i);
  EXPECT_EQ(total & 0xfffffffff, 1234567u);
}

TEST(FlacFragments, ASegmentDecodesToItsSamples) {
  const uint64_t frames = 3 * kBlock + 1000;
  const FlacFragments writer(96000, 2, frames);
  const auto track = FragmentedMp4::parseInitialization(writer.initialization());
  const auto pcm = samples(frames);
  uint64_t time = 1;
  EXPECT_EQ(decoded(track, writer.segment(0, pcm), time), pcm);
  EXPECT_EQ(time, 0u);
  const auto fragments = track.parseSegments(writer.segment(0, pcm));
  EXPECT_EQ(fragments.at(0).durations,
            (std::vector<uint32_t>{kBlock, kBlock, kBlock, 1000}));
}

TEST(FlacFragments, ASegmentAfterASeekStandsAlone) {
  // Frame numbers that take two, three and four bytes to code.
  for (const uint64_t block : {200u, 70000u, 2100000u}) {
    const uint64_t first = block * kBlock;
    const FlacFragments writer(88200, 2, first + 2 * kBlock);
    const auto track =
        FragmentedMp4::parseInitialization(writer.initialization());
    const auto pcm = samples(2 * kBlock, first);
    uint64_t time = 0;
    EXPECT_EQ(decoded(track, writer.segment(first, pcm), time), pcm) << block;
    EXPECT_EQ(time, first);
  }
}

TEST(FlacFragments, KeepsBlocksWhole) {
  const FlacFragments writer(88200, 2, 10 * kBlock);
  EXPECT_THROW(writer.segment(100, samples(kBlock)), std::invalid_argument);
  EXPECT_THROW(writer.segment(0, samples(kBlock + 1)), std::invalid_argument);
  EXPECT_NO_THROW(writer.segment(9 * kBlock, samples(kBlock)));
  EXPECT_THROW(FlacFragments(1 << 20, 2, 1), std::invalid_argument);
  EXPECT_THROW(FlacFragments(88200, 0, 1), std::invalid_argument);
}
