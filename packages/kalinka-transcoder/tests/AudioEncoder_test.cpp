#include "AudioEncoder.h"

#include "TestAudio.h"

#include <cmath>
#include <numbers>

namespace {
std::vector<int32_t> ramp(size_t samples, unsigned bits) {
  std::vector<int32_t> out(samples);
  for (size_t i = 0; i < samples; ++i)
    out[i] = int32_t(uint32_t(i * 2654435761u) >> (32 - bits) << (32 - bits));
  return out;
}

Bytes encode(AudioEncoder &encoder, const std::vector<int32_t> &samples) {
  Bytes out;
  const auto half = samples.size() / 4 * 2;
  encoder.encode(std::span(samples).first(half), out);
  encoder.encode(std::span(samples).subspan(half), out);
  encoder.finish(out);
  return out;
}

uint32_t word(const Bytes &bytes, size_t at) {
  uint32_t value;
  std::memcpy(&value, bytes.data() + at, 4);
  return value;
}
} // namespace

TEST(FlacEncoder, IsLosslessAndStatesItsLength) {
  const auto samples = ramp(20002, 24);
  const auto decoded = decodeFlac(
      encode(*makeEncoder(OutputCodec::Flac, {96000, 2, 24}, 10001), samples));

  EXPECT_EQ(decoded.info.format.sampleRate, 96000u);
  EXPECT_EQ(decoded.info.format.bitsPerSample, 24u);
  EXPECT_EQ(decoded.info.streamSize, 10001u);
  ASSERT_EQ(decoded.pcm.size(), samples.size() * 4);
  for (size_t i = 0; i < samples.size(); ++i)
    ASSERT_EQ(word(decoded.pcm, i * 4) << 8, uint32_t(samples[i])) << i;
}

TEST(FlacEncoder, CanBeAbandonedMidway) {
  auto encoder = makeEncoder(OutputCodec::Flac, {44100, 2, 16}, {});
  Bytes out;
  encoder->encode(ramp(20002, 16), out);
  EXPECT_FALSE(out.empty());
}

TEST(FlacEncoder, EachPullCanSupplyFreshStorage) {
  auto encoder = makeEncoder(OutputCodec::Flac, {48000, 2, 16}, {});
  const auto samples = ramp(65536, 16);
  Bytes stream;
  for (size_t at = 0; at < samples.size(); at += 2048) {
    Bytes block;
    encoder->encode(std::span(samples).subspan(at, 2048), block);
    stream.insert(stream.end(), block.begin(), block.end());
  }
  encoder->finish(stream);
  const auto decoded = decodeFlac(stream);
  ASSERT_EQ(decoded.pcm.size(), samples.size() * 2);
  for (size_t i = 0; i < samples.size(); ++i) {
    int16_t sample;
    std::memcpy(&sample, decoded.pcm.data() + i * 2, sizeof(sample));
    ASSERT_EQ(sample, samples[i] >> 16) << i;
  }
}

TEST(FlacEncoder, RefusesARateFlacCannotCarry) {
  EXPECT_THROW(makeEncoder(OutputCodec::Flac, {1411200, 2, 24}, {}),
               std::runtime_error);
}

TEST(WavEncoder, WritesTheHeaderAndTheTopBits) {
  const std::vector<int32_t> samples{0x12345600, -0x12345600};
  const auto wav =
      encode(*makeEncoder(OutputCodec::Wav, {48000, 2, 24}, 1), samples);

  ASSERT_EQ(wav.size(), 44u + 6);
  EXPECT_EQ(std::string(wav.begin(), wav.begin() + 4), "RIFF");
  EXPECT_EQ(word(wav, 4), 36u + 6);
  EXPECT_EQ(word(wav, 24), 48000u);
  EXPECT_EQ(word(wav, 28), 48000u * 6);
  EXPECT_EQ(word(wav, 40), 6u);
  EXPECT_EQ(Bytes(wav.begin() + 44, wav.begin() + 47),
            (Bytes{0x56, 0x34, 0x12}));
}

TEST(WavEncoder, LeavesALengthItCannotStateOpen) {
  Bytes unknown, tooLong;
  makeEncoder(OutputCodec::Wav, {48000, 2, 16}, {})->finish(unknown);
  makeEncoder(OutputCodec::Wav, {48000, 2, 16}, uint64_t(1) << 31)
      ->finish(tooLong);
  EXPECT_EQ(word(unknown, 40), 0xffffffffu);
  EXPECT_EQ(word(tooLong, 40), 0xffffffffu);
}

TEST(VorbisEncoder, KeepsTheSoundAndTheLength) {
  constexpr size_t kFrames = 48000;
  std::vector<int32_t> samples(kFrames * 2);
  for (size_t i = 0; i < samples.size(); ++i)
    samples[i] = int32_t(
        1e9 * std::sin(2 * std::numbers::pi * 1000 * double(i / 2) / 48000));
  const auto encoder = [] {
    return makeEncoder(OutputCodec::Vorbis, {48000, 2, 24}, {});
  };
  const auto ogg = encode(*encoder(), samples);
  EXPECT_EQ(ogg, encode(*encoder(), samples));

  const auto decoded = decodeVorbis(ogg);
  EXPECT_EQ(decoded.info.format.sampleRate, 48000u);
  EXPECT_EQ(decoded.info.format.channels, 2u);
  ASSERT_EQ(decoded.pcm.size(), samples.size() * 2);
  double error = 0;
  for (size_t i = 0; i < samples.size(); ++i) {
    int16_t sample;
    std::memcpy(&sample, decoded.pcm.data() + i * 2, 2);
    error += std::pow((sample * 65536.0 - samples[i]) / 1e9, 2);
  }
  EXPECT_LT(std::sqrt(error / double(samples.size())), 0.02);
}

TEST(VorbisEncoder, TrackSplitsDoNotChangeTheEncodedStream) {
  const auto input = ramp(48007 * 2, 24);
  const auto make = [] {
    return makeEncoder(OutputCodec::Vorbis, {48000, 2, 24}, {});
  };
  auto encoder = make();
  Bytes bytes;
  for (size_t at = 0; at < input.size(); at += 202)
    encoder->encode(std::span(input).subspan(at, std::min<size_t>(202, input.size() - at)), bytes);
  encoder->finish(bytes);
  EXPECT_EQ(bytes, encode(*make(), input));
  EXPECT_EQ(decodeVorbis(bytes).pcm.size(), input.size() * 2);
}

TEST(VorbisEncoder, QuietInputEmitsAudioBeforeTheRunEnds) {
  auto encoder = makeEncoder(OutputCodec::Vorbis, {48000, 2, 24}, {});
  Bytes headers, audio;
  encoder->encode({}, headers);
  std::vector<int32_t> silence(9600 * 2);
  encoder->encode(silence, audio);
  EXPECT_FALSE(audio.empty());
  EXPECT_LT(audio.size(), 4096u);
}

TEST(VorbisEncoder, CanBeAbandonedMidway) {
  auto encoder = makeEncoder(OutputCodec::Vorbis, {44100, 1, 24}, {});
  Bytes out;
  encoder->encode(ramp(20002, 24), out);
  EXPECT_FALSE(out.empty());
}

TEST(VorbisEncoder, RefusesARateVorbisCannotCarry) {
  EXPECT_THROW(makeEncoder(OutputCodec::Vorbis, {768000, 2, 24}, {}),
               std::runtime_error);
}
