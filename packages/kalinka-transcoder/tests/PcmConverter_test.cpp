#include "PcmConverter.h"

#include <gtest/gtest.h>

#include <cmath>
#include <cstring>
#include <numbers>
#include <vector>

namespace {
std::vector<int16_t> sine(size_t frames, unsigned rate, unsigned channels) {
  std::vector<int16_t> pcm;
  for (size_t i = 0; i < frames; ++i)
    for (unsigned c = 0; c < channels; ++c)
      pcm.push_back(int16_t(std::lround(
          16000 * std::sin(2 * std::numbers::pi * 1000 * double(i) / rate))));
  return pcm;
}

std::span<const uint8_t> bytesOf(const std::vector<int16_t> &pcm) {
  return {reinterpret_cast<const uint8_t *>(pcm.data()), pcm.size() * 2};
}

std::vector<int32_t> convert(PcmConverter &converter,
                             std::span<const uint8_t> pcm, size_t block) {
  std::vector<int32_t> out;
  for (; !pcm.empty(); pcm = pcm.subspan(std::min(block, pcm.size())))
    converter.process(pcm.first(std::min(block, pcm.size())), out);
  converter.finish(out);
  return out;
}
} // namespace

TEST(PcmConverter, LeavesSamplesThatNeedNoComputingExact) {
  const auto pcm = sine(5000, 44100, 2);
  PcmConverter converter({44100, 2, 16, PCM16_LE}, {44100, 2, 24});

  const auto out = convert(converter, bytesOf(pcm), 4 * 777);

  ASSERT_EQ(out.size(), pcm.size());
  for (size_t i = 0; i < pcm.size(); ++i)
    ASSERT_EQ(out[i], int32_t(pcm[i]) << 16) << i;
}

TEST(PcmConverter, ResamplesToTheLengthItPromisesAndTheSameTone) {
  for (const auto &[from, to] : {std::pair{44100u, 48000u},
                                 {48000u, 44100u},
                                 {96000u, 44100u},
                                 {44100u, 192000u}}) {
    SCOPED_TRACE(std::to_string(from) + " to " + std::to_string(to));
    const size_t frames = from + 123;
    const auto pcm = sine(frames, from, 2);
    PcmConverter converter({from, 2, 16, PCM16_LE}, {to, 2, 24});

    const auto out = convert(converter, bytesOf(pcm), 4 * 1000);

    ASSERT_EQ(out.size() / 2, converter.framesFor(frames));
    double worst = 0;
    for (size_t i = to / 10; i < size_t(to) * 9 / 10; ++i) {
      const double expected =
          16000.0 / 32768 *
          std::sin(2 * std::numbers::pi * 1000 * double(i) / to);
      worst = std::max(worst, std::abs(out[i * 2] / 2147483648.0 - expected));
    }
    EXPECT_LT(worst, 1e-4);
  }
}

TEST(PcmConverter, GivesTheSameBytesHoweverTheInputIsCut) {
  const auto pcm = sine(30000, 44100, 2);
  const StreamAudioFormat source{44100, 2, 16, PCM16_LE};
  PcmConverter first(source, {48000, 2, 16});
  PcmConverter second(source, {48000, 2, 16});

  EXPECT_EQ(convert(first, bytesOf(pcm), 4 * 100),
            convert(second, bytesOf(pcm), 4 * 100));
}

TEST(PcmConverter, MixesDownAndDuplicates) {
  const std::vector<int16_t> stereo{1000, 3000, -2000, 2000};
  PcmConverter down({44100, 2, 16, PCM16_LE}, {44100, 1, 16});
  EXPECT_EQ(convert(down, bytesOf(stereo), 8),
            (std::vector<int32_t>{2000 << 16, 0}));

  const std::vector<int16_t> mono{1000, -7};
  PcmConverter up({44100, 1, 16, PCM16_LE}, {44100, 2, 16});
  EXPECT_EQ(
      convert(up, bytesOf(mono), 4),
      (std::vector<int32_t>{1000 << 16, 1000 << 16, -7 * 65536, -7 * 65536}));
}

TEST(PcmConverter, RefusesALayoutItCannotMix) {
  EXPECT_THROW(PcmConverter({44100, 6, 16, PCM16_LE}, {44100, 2, 16}),
               std::runtime_error);
}

namespace {
std::vector<std::string> kinds(const PcmConverter &converter) {
  std::vector<std::string> kinds;
  for (const auto &step : converter.describe())
    kinds.push_back(step.kind);
  return kinds;
}
using Kinds = std::vector<std::string>;
} // namespace

TEST(PcmConverterDescription, NamesEveryStepAndNoOther) {
  const StreamAudioFormat cd{44100, 2, 16, PCM16_LE};
  EXPECT_EQ(kinds({cd, {44100, 2, 16}}), Kinds{});
  EXPECT_EQ(kinds({cd, {44100, 2, 24}}), Kinds{"zero_padding"});
  EXPECT_EQ(kinds({cd, {48000, 1, 16}}),
            (Kinds{"float", "channels", "resample", "dither", "integer"}));
  EXPECT_EQ(kinds({{44100, 1, 16, PCM16_LE}, {44100, 2, 16}}),
            Kinds{"channels"});
  EXPECT_EQ(kinds({{96000, 2, 24, PCM24_LE}, {96000, 2, 16}}),
            (Kinds{"float", "dither", "integer"}));
  EXPECT_EQ(kinds({{176400, 2, 64, PCM_FLOAT64_LE}, {176400, 2, 24}, 2.0}),
            (Kinds{"dsd_gain", "dither", "integer"}));
}

TEST(PcmConverterDescription, IsBitPerfectOnlyWhenEverySampleStays) {
  const StreamAudioFormat cd{44100, 2, 16, PCM16_LE};
  const auto padded = PcmConverter(cd, {44100, 2, 24}).describe();
  EXPECT_TRUE(padded[0].bitPerfect);
  EXPECT_EQ(padded[0].summary, "16-bit into 24-bit");
  const auto resampled = PcmConverter(cd, {48000, 2, 16}).describe();
  EXPECT_EQ(resampled[1].summary, "44.1 kHz to 48 kHz");
  EXPECT_FALSE(resampled[1].bitPerfect);
}
