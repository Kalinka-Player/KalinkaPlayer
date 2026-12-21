#include "browser/DsdPcmStream.h"

#include "dsp/dsd/DsdToPcm.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <cstdint>
#include <random>
#include <span>
#include <stdexcept>
#include <vector>

namespace {
using Bytes = std::vector<uint8_t>;
constexpr unsigned kDsd64 = 2822400, kBlock = 4096;

void tag(Bytes &out, const char *name) { out.insert(out.end(), name, name + 4); }
void num(Bytes &out, uint64_t n, unsigned width, bool little) {
  for (unsigned i = 0; i < width; ++i)
    out.push_back(uint8_t(n >> (8 * (little ? i : width - 1 - i))));
}
uint8_t reversed(uint8_t b) {
  uint8_t r = 0;
  for (int i = 0; i < 8; ++i)
    r |= uint8_t(((b >> i) & 1) << (7 - i));
  return r;
}

/// Interleaved MSB-first DSD, one byte per channel per frame: random, so
/// every filter tap matters.
Bytes audio(size_t bytesPerChannel, unsigned channels = 2) {
  std::mt19937 random(7);
  Bytes out(bytesPerChannel * channels);
  for (auto &b : out)
    b = uint8_t(random());
  return out;
}

/// @p dsd in a DSF, LSB first, its last block group padded.
Bytes dsf(const Bytes &dsd, unsigned channels = 2, unsigned rate = kDsd64) {
  const size_t perChannel = dsd.size() / channels;
  const size_t groups = (perChannel + kBlock - 1) / kBlock;
  const uint64_t data = uint64_t(groups) * kBlock * channels;
  Bytes out;
  tag(out, "DSD ");
  num(out, 28, 8, true);
  num(out, 92 + data, 8, true);
  num(out, 0, 8, true);
  tag(out, "fmt ");
  num(out, 52, 8, true);
  for (uint64_t n : {1u, 0u, channels, channels, rate, 1u})
    num(out, n, 4, true);
  num(out, uint64_t(perChannel) * 8, 8, true);
  num(out, kBlock, 4, true);
  num(out, 0, 4, true);
  tag(out, "data");
  num(out, 12 + data, 8, true);
  for (size_t g = 0; g < groups; ++g)
    for (unsigned c = 0; c < channels; ++c)
      for (size_t i = g * kBlock; i < (g + 1) * kBlock; ++i)
        out.push_back(i < perChannel ? reversed(dsd[i * channels + c]) : 0x69);
  return out;
}

/// @p dsd, stereo, in a DSDIFF that says it is compressed as @p compression.
Bytes dff(const Bytes &dsd, const char *compression = "DSD ") {
  Bytes prop, body;
  tag(prop, "SND ");
  tag(prop, "FS  ");
  num(prop, 4, 8, false);
  num(prop, kDsd64, 4, false);
  tag(prop, "CHNL");
  num(prop, 10, 8, false);
  num(prop, 2, 2, false);
  tag(prop, "SLFT");
  tag(prop, "SRGT");
  tag(prop, "CMPR");
  num(prop, 4, 8, false);
  tag(prop, compression);
  tag(body, "DSD ");
  tag(body, "FVER");
  num(body, 4, 8, false);
  num(body, 0x01050000, 4, false);
  tag(body, "PROP");
  num(body, prop.size(), 8, false);
  body.insert(body.end(), prop.begin(), prop.end());
  tag(body, "DSD ");
  num(body, dsd.size(), 8, false);
  body.insert(body.end(), dsd.begin(), dsd.end());
  Bytes out;
  tag(out, "FRM8");
  num(out, body.size(), 8, false);
  out.insert(out.end(), body.begin(), body.end());
  return out;
}

/// What DsdToPcm makes of @p dsd from the start, with its lag dropped:
/// what the stream must give, however it is fed.
std::vector<std::vector<double>> straight(const Bytes &dsd, size_t frames) {
  DsdToPcm converter({kDsd64, 88200, 2, DsdFilter::Cut30k,
                      DsdBitOrder::MsbFirst});
  std::vector<std::vector<double>> out(2);
  std::vector<double> left(converter.maxFrames(dsd.size())),
      right(converter.maxFrames(dsd.size()));
  double *planes[] = {left.data(), right.data()};
  auto run = [&](const uint8_t *in, size_t bytes) {
    const size_t made = converter.process(in, bytes, planes);
    out[0].insert(out[0].end(), left.begin(), left.begin() + made);
    out[1].insert(out[1].end(), right.begin(), right.begin() + made);
  };
  run(dsd.data(), dsd.size() / 2);
  const Bytes idle(2 * 4096, 0x69);
  while (out[0].size() < frames + converter.latency())
    run(idle.data(), 4096);
  for (auto &channel : out) {
    channel.erase(channel.begin(), channel.begin() + converter.latency());
    channel.resize(frames);
  }
  return out;
}

/// Feeds @p stream @p file from @p offset in @p chunk-byte pieces and takes
/// everything, as a fetching caller would.
std::vector<std::vector<double>> drain(DsdPcmStream &stream, const Bytes &file,
                                       uint64_t offset, size_t chunk) {
  std::vector<std::vector<double>> out(stream.channels());
  std::vector<double> left(8192), right(8192);
  double *planes[] = {left.data(), right.data()};
  while (true) {
    while (const size_t got = stream.take(planes, 8192)) {
      out[0].insert(out[0].end(), left.begin(), left.begin() + got);
      out[1].insert(out[1].end(), right.begin(), right.begin() + got);
    }
    if (stream.fed())
      return out;
    if (offset >= file.size()) {
      ADD_FAILURE() << "ran out of file before the audio ended";
      return out;
    }
    const size_t count = std::min<size_t>(chunk, file.size() - offset);
    stream.feed(std::span(file).subspan(offset, count));
    offset += count;
  }
}

std::unique_ptr<DsdPcmStream> opened(const Bytes &file) {
  auto stream = DsdPcmStream::open(file);
  if (!stream)
    throw std::runtime_error("the header did not fit");
  return stream;
}
} // namespace

TEST(DsdPcmStream, ReadsTheHeader) {
  const auto stream = opened(dsf(audio(10 * kBlock + 100)));
  EXPECT_EQ(stream->channels(), 2u);
  EXPECT_EQ(stream->dsdRate(), kDsd64);
  EXPECT_EQ(stream->pcmRate(), 88200u);
  EXPECT_EQ(stream->frames(), uint64_t(10 * kBlock + 100) * 8 / 32);
  EXPECT_EQ(stream->position(), 0u);
}

TEST(DsdPcmStream, ConvertsAtTheRequestedRateAndFilter) {
  const auto file = dsf(audio(10 * kBlock));
  for (unsigned multiple : {1u, 2u, 4u, 8u}) {
    for (auto filter : {"auto", "30k", "50k", "wide"}) {
      const auto stream = DsdPcmStream::open(
          file, std::to_string(multiple) + "x", filter);
      ASSERT_TRUE(stream);
      EXPECT_EQ(stream->pcmRate(), multiple * 44100);
      EXPECT_EQ(stream->frames(), uint64_t(10 * kBlock) * multiple / 8);
    }
  }
  EXPECT_THROW(DsdPcmStream::open(file, "3x"), std::invalid_argument);
  EXPECT_THROW(DsdPcmStream::open(file, "2x", "bad"), std::invalid_argument);
}

TEST(DsdPcmStream, WaitsForTheWholeHeader) {
  const auto file = dff(audio(kBlock));
  for (const size_t cut : {0, 3, 20, 60})
    EXPECT_EQ(DsdPcmStream::open(std::span(file).first(cut)), nullptr) << cut;
  EXPECT_NE(DsdPcmStream::open(file), nullptr);
}

TEST(DsdPcmStream, RefusesWhatItCannotPlay) {
  Bytes wav;
  tag(wav, "RIFF");
  wav.resize(64);
  EXPECT_THROW(DsdPcmStream::open(wav), std::runtime_error);
  EXPECT_THROW(DsdPcmStream::open(dff(audio(kBlock), "DST ")),
               std::runtime_error);
}

TEST(DsdPcmStream, ConvertsTheWholeFileAsTheConverterDoes) {
  const auto dsd = audio(5 * kBlock + 1234);
  const auto file = dsf(dsd);
  auto stream = opened(file);
  const auto want = straight(dsd, stream->frames());
  const auto offset = stream->seek(0);
  const auto got = drain(*stream, file, offset, 1000);
  ASSERT_EQ(got[0].size(), stream->frames());
  EXPECT_EQ(got, want);
  EXPECT_EQ(stream->position(), stream->frames());
}

TEST(DsdPcmStream, SeeksToTheSamplesTheStartGave) {
  const auto dsd = audio(12 * kBlock + 777);
  const auto file = dsf(dsd);
  auto stream = opened(file);
  const auto whole = straight(dsd, stream->frames());
  for (const uint64_t target : {uint64_t(1), uint64_t(4096), uint64_t(5000),
                                stream->frames() - 300, stream->frames()}) {
    const auto offset = stream->seek(target);
    EXPECT_EQ(stream->position(), target);
    const auto got = drain(*stream, file, offset, 4096 * 2 + 5);
    ASSERT_EQ(got[0].size(), stream->frames() - target) << target;
    for (unsigned c = 0; c < 2; ++c)
      EXPECT_TRUE(std::equal(got[c].begin(), got[c].end(),
                             whole[c].begin() + target))
          << "channel " << c << " after a seek to " << target;
  }
}

TEST(DsdPcmStream, ReadsDsdiffAsItReadsDsf) {
  const auto dsd = audio(3 * kBlock);
  auto fromDsf = opened(dsf(dsd));
  auto fromDff = opened(dff(dsd));
  ASSERT_EQ(fromDsf->frames(), fromDff->frames());
  const auto dsfFile = dsf(dsd), dffFile = dff(dsd);
  const auto a = drain(*fromDsf, dsfFile, fromDsf->seek(1000), 3000);
  const auto b = drain(*fromDff, dffFile, fromDff->seek(1000), 3000);
  EXPECT_EQ(a, b);
}

TEST(DsdPcmStream, IgnoresWhatFollowsTheAudio) {
  const auto dsd = audio(2 * kBlock);
  auto file = dff(dsd);
  auto stream = opened(file);
  const auto want = straight(dsd, stream->frames());
  file.resize(file.size() + 5000, 0xee);
  EXPECT_EQ(drain(*stream, file, stream->seek(0), 70000), want);
}

TEST(DsdPcmStream, RefusesARateWithNoConversion) {
  EXPECT_THROW(DsdPcmStream::open(dsf(audio(kBlock), 2, 2822400 + 8)),
               std::runtime_error);
}
