#include "AlsaAudioEmitter.h"
#include "AudioGraphHttpStream.h"
#include "AudioPlayer.h"
#include "AudioSampleFormat.h"
#include "ContainerTestSupport.h"
#include "DsdContainer.h"
#include "DsdFormat.h"
#include "LocalHttpServer.h"
#include "ScopedAlsaConfig.h"
#include "player/StateTranslator.h"
#include <filesystem>
#include <fstream>
#include <gtest/gtest.h>
#include <random>
#include <unistd.h>

namespace {
using container_test::bitsReversed;
using container_test::Bytes;
using container_test::BytesInput;
using container_test::drain;
using namespace std::chrono_literals;
constexpr size_t BUFFER_SIZE = 65536;
void append(Bytes &out, std::span<const uint8_t> data) {
  out.insert(out.end(), data.begin(), data.end());
}
void tag(Bytes &out, const char *s) { out.insert(out.end(), s, s + 4); }
void num(Bytes &out, uint64_t n, unsigned width, bool little = false) {
  for (unsigned i = 0; i < width; ++i)
    out.push_back(n >> (8 * (little ? i : width - 1 - i)));
}
Bytes dsf(unsigned order = 8, unsigned channels = 2, unsigned rate = 2822400,
          unsigned trailingBlocks = 0) {
  const uint64_t data = uint64_t(channels) * 4096 * (1 + trailingBlocks);
  Bytes out;
  tag(out, "DSD ");
  num(out, 28, 8, true);
  num(out, 92 + data, 8, true);
  num(out, 0, 8, true);
  tag(out, "fmt ");
  num(out, 52, 8, true);
  for (auto n : {1u, 0u, channels, channels, rate, order})
    num(out, n, 4, true);
  num(out, 4096 * 8, 8, true);
  num(out, 4096, 4, true);
  num(out, 0, 4, true);
  tag(out, "data");
  num(out, 12 + data, 8, true);
  for (unsigned c = 0; c < channels; ++c)
    for (unsigned i = 0; i < 4096; ++i)
      out.push_back((i + 17 * c) & 255);
  out.resize(out.size() + data - channels * 4096, 0x5a);
  return out;
}
constexpr size_t DSF_FILE_SIZE_AT = 12, DSF_SAMPLE_COUNT_AT = 64,
                 DSF_DATA_SIZE_AT = 84, DSF_AUDIO_AT = 92;
void overwrite(Bytes &out, size_t at, uint64_t n) {
  for (unsigned i = 0; i < 8; ++i)
    out[at + i] = n >> (8 * i);
}
Bytes chunk(const char *name, const Bytes &data) {
  Bytes out;
  tag(out, name);
  num(out, data.size(), 8);
  append(out, data);
  if (data.size() & 1)
    out.push_back(0);
  return out;
}
Bytes dff(bool dst = false) {
  Bytes prop;
  tag(prop, "SND ");
  Bytes rate;
  num(rate, 2822400, 4);
  append(prop, chunk("FS  ", rate));
  Bytes channels;
  num(channels, 2, 2);
  tag(channels, "SLFT");
  tag(channels, "SRGT");
  append(prop, chunk("CHNL", channels));
  Bytes compression;
  tag(compression, dst ? "DST " : "DSD ");
  compression.push_back(0);
  append(prop, chunk("CMPR", compression));
  Bytes body;
  tag(body, "DSD ");
  append(body, chunk("PROP", prop));
  append(body, chunk("DSD ", {0x01, 0x81, 0x02, 0x82, 0x03, 0x83, 0x04, 0x84}));
  return chunk("FRM8", body);
}
DsdContainer::SelectOutput select(AudioSampleFormat format) {
  return [format](unsigned rate, unsigned channels) {
    return StreamAudioFormat{rate / dsdBitsPerFrame(format), channels, 1,
                             format, rate};
  };
}
std::unique_ptr<ContainerFormat> dsd(AudioSampleFormat format) {
  return std::make_unique<DsdContainer>(select(format));
}
} // namespace

TEST(DsdPacking, NativeAndDopVectorsPreserveChronologicalBits) {
  const Bytes input{0x01, 0x81, 0x02, 0x82, 0x03, 0x83, 0x04, 0x84};
  EXPECT_EQ(packDsd(input, 2, DSD_U8, 0), input);
  EXPECT_EQ(packDsd(input, 2, DSD_U16_LE, 0),
            (Bytes{2, 1, 0x82, 0x81, 4, 3, 0x84, 0x83}));
  EXPECT_EQ(packDsd(input, 2, DSD_U16_BE, 0),
            (Bytes{1, 2, 0x81, 0x82, 3, 4, 0x83, 0x84}));
  EXPECT_EQ(packDsd(input, 2, DSD_U32_LE, 0),
            (Bytes{4, 3, 2, 1, 0x84, 0x83, 0x82, 0x81}));
  EXPECT_EQ(packDsd(input, 2, DSD_U32_BE, 0),
            (Bytes{1, 2, 3, 4, 0x81, 0x82, 0x83, 0x84}));
  EXPECT_EQ(packDsd(input, 2, DOP24_3LE, 0),
            (Bytes{2, 1, 5, 0x82, 0x81, 5, 4, 3, 0xfa, 0x84, 0x83, 0xfa}));
  EXPECT_EQ(packDsd(input, 2, DOP32_LE, 1),
            (Bytes{0, 2, 1, 0xfa, 0, 0x82, 0x81, 0xfa, 0, 4, 3, 5, 0, 0x84,
                   0x83, 5}));
}
TEST(DsdPacking, RawBytesAreHandedOnAsTheyCameForAnyChannelCount) {
  const Bytes input{0x01, 0x81, 0x02, 0x82, 0x03, 0x83};
  EXPECT_EQ(packDsd(input, 1, DSD_U8, 7), input);
  EXPECT_EQ(packDsd(input, 3, DSD_U8, 1), input);
  EXPECT_THROW(packDsd(input, 4, DSD_U8, 0), std::invalid_argument);
  Bytes block = input;
  const auto *bytes = block.data();
  EXPECT_EQ(packDsd(std::move(block), 2, DSD_U8, 0).data(), bytes)
      << "handed back, not copied";
}
TEST(DsdPacking, FinalFrameUsesDsdSilence) {
  EXPECT_EQ(packDsd(Bytes{1, 0x81}, 2, DOP24_LE, 0),
            (Bytes{0x69, 1, 5, 0, 0x69, 0x81, 5, 0}));
  EXPECT_THROW(packDsd(Bytes{1}, 2, DSD_U8, 0), std::invalid_argument);
}
std::string refusal(const OutputCapabilities &caps, const char *mode,
                    unsigned rate, unsigned channels) {
  try {
    chooseDsdOutput(caps, mode, rate, channels);
  } catch (const std::runtime_error &ex) {
    return ex.what();
  }
  return "accepted";
}
TEST(DsdCapabilities, PcmTakesRawBytesForTheStageOnAnyOutput) {
  const OutputCapabilities shared{DeviceAccess::Shared, "", {}};
  const auto format = chooseDsdOutput(shared, "pcm", 2822400, 2);
  EXPECT_EQ(format.sampleFormat, DSD_RAW);
  EXPECT_EQ(format.sampleRate, 352800u) << "one byte a channel per frame";
  EXPECT_EQ(format.dsdSampleRate, 2822400u);
  EXPECT_EQ(format.channels, 2u);
}
TEST(DsdCapabilities, PcmIsRefusedOnAnOutputTakingNoRateOfTheFamily) {
  const OutputCapabilities caps{
      DeviceAccess::Exclusive,
      "",
      {{48000, 2, 24, PCM24_LE}, {96000, 2, 24, PCM24_LE}}};
  EXPECT_EQ(refusal(caps, "pcm", 2822400, 2),
            "This output cannot play DSD64 as PCM: it takes none of 44.1, "
            "88.2, 176.4 or 352.8 kHz");
  EXPECT_EQ(chooseDsdOutput(caps, "pcm", 3072000, 2).sampleFormat, DSD_RAW)
      << "DSD of the family it does take";
}
TEST(DsdCapabilities, ExactCombinationRequired) {
  OutputCapabilities caps{
      DeviceAccess::Exclusive,
      "",
      {{176400, 2, 24, PCM24_LE}, {88200, 2, 1, DSD_U32_LE, 2822400}}};
  EXPECT_EQ(chooseDsdOutput(caps, "native", 2822400, 2).sampleFormat,
            DSD_U32_LE);
  EXPECT_EQ(chooseDsdOutput(caps, "dop", 2822400, 2).sampleFormat, DOP24_LE);
  EXPECT_EQ(refusal(caps, "native", 5644800, 2),
            "This output cannot play DSD128 stereo as native DSD");
  EXPECT_EQ(refusal(caps, "native", 2822400, 1),
            "This output cannot play DSD64 mono as native DSD");
  EXPECT_EQ(refusal(caps, "dop", 5644800, 2),
            "This output cannot play DSD128 stereo as DoP");
  EXPECT_EQ(refusal(caps, "native", 3072000, 2),
            "This output cannot play DSD64 stereo as native DSD");
  EXPECT_EQ(refusal(caps, "disabled", 2822400, 2), DSD_DISABLED_ERROR);
  caps.formats.pop_back();
  EXPECT_EQ(refusal(caps, "native", 2822400, 2),
            std::string("This output cannot play DSD64 stereo as native DSD") +
                DSD_TRY_DOP);
  caps.formats.front().bitsPerSample = 16;
  EXPECT_EQ(refusal(caps, "native", 2822400, 2),
            "This output cannot play DSD64 stereo as native DSD")
      << "DoP would not fit";
  caps.access = DeviceAccess::Shared;
  EXPECT_EQ(refusal(caps, "dop", 2822400, 2), DSD_SHARED_OUTPUT_ERROR);
  EXPECT_EQ(refusal({DeviceAccess::Unknown, "No such device", {}}, "native",
                    2822400, 2),
            "Output device unavailable: No such device");
}
TEST(DsdCapabilities, AutomaticPlaysNativelyWhereItCanAndConvertsElsewhere) {
  OutputCapabilities caps{
      DeviceAccess::Exclusive,
      "",
      {{176400, 2, 24, PCM24_LE}, {88200, 2, 1, DSD_U32_LE, 2822400}}};
  const auto automatic = [&caps](bool nativeAllowed, unsigned rate) {
    return chooseAutomaticDsdOutput(caps, caps.formats, nativeAllowed, rate, 2);
  };
  EXPECT_EQ(automatic(true, 2822400).sampleFormat, DSD_U32_LE);
  const auto dsd128 = automatic(true, 5644800);
  EXPECT_EQ(dsd128.sampleFormat, DSD_RAW) << "no native DSD128";
  EXPECT_EQ(dsd128.sampleRate, 705600u);
  EXPECT_EQ(dsd128.dsdSampleRate, 5644800u);
  EXPECT_EQ(automatic(false, 2822400).sampleFormat, DSD_RAW)
      << "a volume control that is not Fixed output";
  caps.formats.pop_back();
  EXPECT_EQ(automatic(true, 2822400).sampleFormat, DSD_RAW)
      << "converted rather than sent as DoP, which the DAC may not decode";
  caps.access = DeviceAccess::Shared;
  caps.formats.push_back({88200, 2, 1, DSD_U32_LE, 2822400});
  EXPECT_EQ(automatic(true, 2822400).sampleFormat, DSD_RAW);
}
TEST(DsdCapabilities, RatesPlayedAsDsdGoByTheModeAndTheCard) {
  using Rates = std::vector<unsigned>;
  OutputCapabilities caps{DeviceAccess::Exclusive,
                          "",
                          {{176400, 2, 24, PCM24_LE},
                           {352800, 2, 32, PCM32_LE},
                           {88200, 2, 1, DSD_U32_LE, 2822400},
                           {176400, 1, 1, DSD_U32_LE, 5644800}}};
  EXPECT_EQ(dsdRates(caps, "auto"), Rates{2822400}) << "mono does not count";
  EXPECT_EQ(dsdRates(caps, "native"), Rates{2822400});
  EXPECT_EQ(dsdRates(caps, "dop"), (Rates{2822400, 5644800}));
  EXPECT_EQ(dsdRates(caps, "pcm"), Rates{});
  EXPECT_EQ(dsdRates(caps, "disabled"), Rates{});
  caps.access = DeviceAccess::Shared;
  EXPECT_EQ(dsdRates(caps, "dop"), Rates{});
}
TEST(DsdCapabilities, AutomaticRefusesWhatItCanNeitherPlayNorConvert) {
  const OutputCapabilities caps{
      DeviceAccess::Exclusive, "", {{48000, 2, 24, PCM24_LE}}};
  try {
    chooseAutomaticDsdOutput(caps, caps.formats, true, 2822400, 2);
    ADD_FAILURE() << "accepted";
  } catch (const std::runtime_error &refused) {
    EXPECT_STREQ(refused.what(),
                 "This output cannot play DSD64 as PCM: it takes none of "
                 "44.1, 88.2, 176.4 or 352.8 kHz");
  }
}
TEST(DsdCapabilities, DirectPlaysOnlyNativelyAndNamesTheVolumeOnlyWhereItHelps) {
  OutputCapabilities caps{
      DeviceAccess::Exclusive,
      "",
      {{176400, 2, 24, PCM24_LE}, {88200, 2, 1, DSD_U32_LE, 2822400}}};
  const auto direct = [&caps](bool nativeAllowed,
                              unsigned rate) -> std::string {
    try {
      return sampleFormatToString(
          chooseDirectDsdOutput(caps, nativeAllowed, rate, 2).sampleFormat);
    } catch (const std::runtime_error &refused) {
      return refused.what();
    }
  };
  const std::string refused = std::string(DSD_DIRECT_ERROR) + ": ";
  EXPECT_EQ(direct(true, 2822400), "DSD_U32_LE");
  EXPECT_EQ(direct(false, 2822400), refused + DSD_FIXED_VOLUME_ERROR);
  EXPECT_EQ(direct(false, 5644800),
            refused + "This output cannot play DSD128 stereo as native DSD")
      << "Fixed output would not make it play";
  caps.formats.pop_back();
  EXPECT_EQ(direct(true, 2822400),
            refused + "This output cannot play DSD64 stereo as native DSD" +
                DSD_TRY_DOP)
      << "a PCM-only card gets neither raw DSD nor DoP";
  caps.access = DeviceAccess::Shared;
  EXPECT_EQ(direct(false, 2822400), refused + DSD_SHARED_OUTPUT_ERROR);
}
TEST(DsdCapabilities, NullIsNotHardwareDsd) {
  const auto caps = probeOutput("null");
  EXPECT_EQ(caps.access, DeviceAccess::Shared);
  for (const auto &format : caps.formats)
    EXPECT_FALSE(isDsd(format.sampleFormat));
  const auto missing = probeOutput("kalinka-device-that-does-not-exist");
  EXPECT_EQ(missing.access, DeviceAccess::Unknown);
  EXPECT_FALSE(missing.error.empty());
}
TEST(DsdDecoder, DsfBlocksAndBothBitOrders) {
  for (auto order : {1u, 8u}) {
    ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
    decoder.connectTo(std::make_shared<BytesInput>(dsf(order)));
    const auto result = drain(decoder);
    ASSERT_EQ(result.size(), 8192u);
    EXPECT_EQ(result[2], order == 1 ? 0x80 : 1);
    EXPECT_EQ(result[3], order == 1 ? 0x48 : 18);
    EXPECT_EQ(decoder.getState().streamInfo->durationMs(), 11u);
  }
}
TEST(DsdDecoder, DsfBlocksPastTheSampleCountAreNotPlayed) {
  ContainerStreamDecoder exact(1, dsd(DSD_U8), BUFFER_SIZE);
  exact.connectTo(std::make_shared<BytesInput>(dsf()));
  ContainerStreamDecoder padded(1, dsd(DSD_U8), BUFFER_SIZE);
  padded.connectTo(std::make_shared<BytesInput>(dsf(8, 2, 2822400, 1)));
  EXPECT_EQ(drain(padded), drain(exact));
  EXPECT_EQ(padded.getState().state, AudioGraphNodeState::FINISHED);
}
TEST(DsdDecoder, DsfSampleCountPastTheDataPlaysTheWholeBlockGroups) {
  ContainerStreamDecoder exact(1, dsd(DSD_U8), BUFFER_SIZE);
  exact.connectTo(std::make_shared<BytesInput>(dsf()));
  const auto expected = drain(exact);
  auto overcounted = dsf();
  overwrite(overcounted, DSF_SAMPLE_COUNT_AT, 4096 * 8 + 1);
  auto shortLastGroup = dsf(8, 2, 2822400, 1);
  overwrite(shortLastGroup, DSF_SAMPLE_COUNT_AT, 2 * 4096 * 8);
  overwrite(shortLastGroup, DSF_DATA_SIZE_AT, 2 * 2 * 4096);
  for (const auto &bytes : {overcounted, shortLastGroup}) {
    ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
    decoder.connectTo(std::make_shared<BytesInput>(bytes));
    EXPECT_EQ(drain(decoder), expected);
    EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
    EXPECT_EQ(decoder.getState().streamInfo->durationMs(), 11u);
  }
}
TEST(DsdDecoder, MonoDsfSampleCountPastTheDataPlaysTheWholeBlock) {
  ContainerStreamDecoder exact(1, dsd(DSD_U8), BUFFER_SIZE);
  exact.connectTo(std::make_shared<BytesInput>(dsf(8, 1)));
  const auto expected = drain(exact);
  auto overcounted = dsf(8, 1, 2822400, 1);
  overwrite(overcounted, DSF_SAMPLE_COUNT_AT, 3 * 4096 * 8);
  ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(overcounted));
  const auto played = drain(decoder);
  ASSERT_EQ(played.size(), 2 * expected.size());
  EXPECT_TRUE(std::equal(expected.begin(), expected.end(), played.begin()));
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
}
TEST(DsdDecoder, DsfDataSizeTooLargeToCountInSamplesKeepsTheSampleCount) {
  ContainerStreamDecoder exact(1, dsd(DSD_U8), BUFFER_SIZE);
  exact.connectTo(std::make_shared<BytesInput>(dsf()));
  auto huge = dsf();
  overwrite(huge, DSF_FILE_SIZE_AT, (uint64_t(1) << 62) + 92);
  overwrite(huge, DSF_DATA_SIZE_AT, (uint64_t(1) << 62) + 12);
  ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(huge));
  EXPECT_EQ(drain(decoder), drain(exact));
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
}
TEST(DsdDecoder, DsfDataWithoutAWholeBlockGroupIsRefused) {
  auto bytes = dsf();
  overwrite(bytes, DSF_DATA_SIZE_AT, 2 * 4096);
  ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(bytes));
  EXPECT_TRUE(drain(decoder).empty());
  ASSERT_TRUE(decoder.getState().error);
  EXPECT_EQ(decoder.getState().error->message,
            "DSF data holds no complete block");
}
TEST(DsdDecoder, DffStreamsWithoutSeekingAndPacksDop) {
  ContainerStreamDecoder decoder(1, dsd(DOP24_3LE), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(dff(), false));
  EXPECT_EQ(drain(decoder),
            (Bytes{2, 1, 5, 0x82, 0x81, 5, 4, 3, 0xfa, 0x84, 0x83, 0xfa}));
  EXPECT_EQ(decoder.seekTo(0), size_t(-1));
}
TEST(DsdDecoder, SeeksInsideDsfChannelBlocksAndRestartsAfterEof) {
  ContainerStreamDecoder decoder(1, dsd(DOP24_LE), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(dsf()));
  ASSERT_EQ(drain(decoder).size(), 16384u);
  ASSERT_EQ(decoder.seekTo(10), 10u);
  const auto result = drain(decoder);
  ASSERT_EQ(result.size(), 16304u);
  EXPECT_EQ(result[0], 21);
  EXPECT_EQ(result[1], 20);
  EXPECT_EQ(result[4], 38);
  EXPECT_EQ(result[5], 37);
  EXPECT_EQ(decoder.streamReadPosition(), 2048);
}
TEST(DsdDecoder, LsbFirstDsfPlaysEveryByteOfEveryGroupBeforeAndAfterASeek) {
  constexpr size_t kBlock = 4096, kGroups = 3, kBytes = 2 * kBlock + 1235;
  constexpr unsigned kTrailingBits = 5;
  auto file = dsf(1, 2, 2822400, kGroups - 1);
  overwrite(file, DSF_SAMPLE_COUNT_AT, (kBytes - 1) * 8 + kTrailingBits);
  std::mt19937 random(2);
  for (auto at = file.begin() + DSF_AUDIO_AT; at != file.end(); ++at)
    *at = uint8_t(random());
  Bytes expected;
  for (size_t b = 0; b < kBytes; ++b)
    for (size_t c = 0; c < 2; ++c)
      expected.push_back(bitsReversed(
          file[DSF_AUDIO_AT + (b / kBlock * 2 + c) * kBlock + b % kBlock]));
  const auto played = uint8_t(0xff << (8 - kTrailingBits));
  for (auto at = expected.end() - 2; at != expected.end(); ++at)
    *at = (*at & played) | (0x69 & ~played);
  ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(file));
  EXPECT_EQ(drain(decoder), expected);
  constexpr size_t kSeek = kBlock + 777;
  ASSERT_EQ(decoder.seekTo(kSeek), kSeek);
  EXPECT_EQ(drain(decoder),
            Bytes(expected.begin() + 2 * kSeek, expected.end()));
}
TEST(DsdDecoder, StartOffsetUsesTransportFrames) {
  ContainerStreamDecoder decoder(1, dsd(DSD_U32_LE), BUFFER_SIZE, 1);
  decoder.connectTo(std::make_shared<BytesInput>(dsf()));
  const auto result = drain(decoder);
  ASSERT_EQ(result.size(), (1024u - 88) * 8);
  EXPECT_EQ(result[0], 99);
  EXPECT_EQ(result[3], 96);
}
TEST(DsdDecoder, MonoAndHigherRate) {
  ContainerStreamDecoder decoder(1, dsd(DSD_U16_BE), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(dsf(8, 1, 11289600)));
  ASSERT_EQ(drain(decoder).size(), 4096u);
  EXPECT_EQ(decoder.getState().streamInfo->format.dsdSampleRate, 11289600u);
}
TEST(DsdDecoder, MalformedAndCompressedFilesFailWithoutPcmFallback) {
  auto truncated = dsf();
  truncated.resize(100);
  auto malformed = dsf();
  malformed[4] = 0xff;
  auto badChannels = dsf();
  badChannels[52] = 6;
  auto badSize = dff();
  badSize[4] = 0xff;
  for (auto bytes : {truncated, malformed, badChannels, badSize, dff(true),
                     Bytes{1, 2, 3}}) {
    ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
    decoder.connectTo(std::make_shared<BytesInput>(bytes));
    EXPECT_TRUE(drain(decoder).empty());
    EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::ERROR);
  }
}
TEST(DsdDecoder, RefusesMetadataThatPushesTheAudioPastTheLimit) {
  Bytes body;
  tag(body, "DSD ");
  tag(body, "JUNK");
  num(body, container::MAX_HEADER_BYTES, 8);
  Bytes file;
  tag(file, "FRM8");
  num(file, body.size() + container::MAX_HEADER_BYTES, 8);
  append(file, body);
  ContainerStreamDecoder decoder(1, dsd(DSD_U8), BUFFER_SIZE);
  decoder.connectTo(std::make_shared<BytesInput>(file, true, false));
  EXPECT_TRUE(drain(decoder).empty());
  ASSERT_TRUE(decoder.getState().error);
  EXPECT_EQ(decoder.getState().error->message, "DSD header is too large");
}
TEST(DsdState, SourceAndCarrierRatesAreDistinct) {
  StreamInfo info{{176400, 2, 1, DOP24_LE, 2822400}, FRAMES, 176400};
  StreamState state{AudioGraphNodeState::STREAMING, 500, info};
  state.deviceInfo =
      DeviceInfo{{176400, 2, 24, DOP24_LE}, DeviceAccess::Exclusive};
  kalinka::renderer::v1::PlaybackStateChanged out;
  state_translator::fillPlaybackStateChanged(state, "track", 0, out);
  EXPECT_EQ(out.format().sample_rate_hz(), 2822400u);
  EXPECT_EQ(out.format().bits_per_sample(), 1u);
  EXPECT_EQ(out.device_info().format().sample_rate_hz(), 176400u);
  EXPECT_EQ(out.duration_ms(), 1000u);
}

TEST(DsdPacking, EmitterMarkersSurviveOddBuffersPauseSilenceAndSourceChange) {
  uint64_t frame = 0;
  auto first = packDsd(Bytes{1, 2}, 1, DOP24_LE, 0);
  stampDopMarkers(first, 1, DOP24_LE, frame);
  EXPECT_EQ(first[2], 5);
  Bytes paused(12, 0x69);
  stampDopMarkers(paused, 1, DOP24_LE, frame);
  EXPECT_EQ(paused, (Bytes{0x69, 0x69, 0xfa, 0, 0x69, 0x69, 5, 0, 0x69, 0x69,
                           0xfa, 0}));
  auto next = packDsd(Bytes{3, 4}, 1, DOP24_LE, 0);
  stampDopMarkers(next, 1, DOP24_LE, frame);
  EXPECT_EQ(next, (Bytes{4, 3, 5, 0}));
  EXPECT_EQ(frame, 5u);
}
TEST(DsdPacking, PcmOperationsRejectDsdAndLeaveBitsUntouched) {
  Bytes source{1, 2, 3, 4}, dest(16);
  EXPECT_THROW(convertSampleFormat(source.data(), DSD_U8, 4, dest.data(),
                                   PCM16_LE, dest.size()),
               std::invalid_argument);
  EXPECT_THROW(convertSampleFormat(source.data(), PCM16_LE, 2, dest.data(),
                                   DOP24_LE, dest.size()),
               std::invalid_argument);
  EXPECT_EQ(source, (Bytes{1, 2, 3, 4}));
}
StreamState awaitError(AudioPlayer &player) {
  const auto deadline = std::chrono::steady_clock::now() + 3s;
  auto state = player.getState();
  while (state.state != AudioGraphNodeState::ERROR &&
         std::chrono::steady_clock::now() < deadline) {
    std::this_thread::sleep_for(1ms);
    state = player.getState();
  }
  return state;
}
/// Why a player with @p settings refuses a DSD64 file.
std::string refusalOfAFile(const Config &settings) {
  const auto path = std::filesystem::temp_directory_path() /
                    ("kalinka-dsd-" + std::to_string(getpid()) + ".dsf");
  {
    std::ofstream file(path, std::ios::binary);
    const auto bytes = dsf();
    file.write(reinterpret_cast<const char *>(bytes.data()), bytes.size());
  }
  AudioPlayer player(settings);
  player.append(1, "file://" + path.string(), FormatDsd);
  const auto state = awaitError(player);
  std::filesystem::remove(path);
  EXPECT_EQ(state.state, AudioGraphNodeState::ERROR);
  return state.error ? state.error->message : "";
}
TEST(DsdPlayback, OutputModeAndDeviceReachTheContainerReader) {
  EXPECT_EQ(refusalOfAFile(
                {{"output.alsa.device", "null"}, {"output.dsd_mode", "dop"}}),
            DSD_SHARED_OUTPUT_ERROR);
}
TEST(DsdPlayback, PcmIsRefusedFromTheRatesTheOutputTakes) {
  const ScopedAlsaConfig alsa{
      "pcm.at48 { type plug slave { pcm { type null } rate 48000 } }\n"};
  EXPECT_EQ(refusalOfAFile(
                {{"output.alsa.device", "at48"}, {"output.dsd_mode", "pcm"}}),
            "This output cannot play DSD64 as PCM: it takes none of 44.1, "
            "88.2, 176.4 or 352.8 kHz");
}
TEST(DsdPlayback, AutomaticIsRefusedOnlyWhereItCannotConvertEither) {
  const ScopedAlsaConfig alsa{
      "pcm.at48 { type plug slave { pcm { type null } rate 48000 } }\n"};
  EXPECT_EQ(refusalOfAFile(
                {{"output.alsa.device", "at48"}, {"output.dsd_mode", "auto"}}),
            "This output cannot play DSD64 as PCM: it takes none of 44.1, "
            "88.2, 176.4 or 352.8 kHz");
}
TEST(DsdPlayback, DisabledOutputRefusesBeforeReadingTheFile) {
  AudioPlayer player(
      {{"output.alsa.device", "null"}, {"output.dsd_mode", "disabled"}});
  player.append(1, "file:///nonexistent/track.dsf", FormatDsd);
  const auto state = awaitError(player);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error);
  EXPECT_EQ(state.error->message, DSD_DISABLED_ERROR);
}

TEST(DsdCapabilities, DopNeedsTwentyFourSignificantBits) {
  OutputCapabilities caps{
      DeviceAccess::Exclusive, "test", {{176400, 2, 16, PCM32_LE}}};
  EXPECT_THROW(chooseDsdOutput(caps, "dop", 2822400, 2), std::runtime_error);
  caps.formats[0].bitsPerSample = 24;
  EXPECT_EQ(chooseDsdOutput(caps, "dop", 2822400, 2).sampleFormat, DOP32_LE);
}

TEST(DsdDecoder, HttpRangeSeekingAndSequentialPlaybackUseExistingInput) {
  const auto path = std::filesystem::temp_directory_path() /
                    ("kalinka-dsd-http-" + std::to_string(getpid()) + ".dsf");
  {
    std::ofstream file(path, std::ios::binary);
    const auto bytes = dsf();
    file.write(reinterpret_cast<const char *>(bytes.data()), bytes.size());
  }
  {
    LocalHttpServer server(path.string());
    for (const auto &route : {"/ranged", "/whole"}) {
      auto input = std::make_shared<AudioGraphHttpStream>(1, server.url(route),
                                                          32768, 4096);
      ContainerStreamDecoder decoder(1, dsd(DOP24_LE), BUFFER_SIZE);
      decoder.connectTo(input);
      EXPECT_EQ(drain(decoder).size(), 16384u);
      if (std::string(route) == "/ranged") {
        ASSERT_EQ(decoder.seekTo(10), 10u);
        auto result = drain(decoder);
        ASSERT_EQ(result.size(), 16304u);
        EXPECT_EQ(result[0], 21);
      }
    }
    auto missing = std::make_shared<AudioGraphHttpStream>(
        2, server.url("/missing"), 32768, 4096);
    ContainerStreamDecoder decoder(2, dsd(DOP24_LE), BUFFER_SIZE);
    decoder.connectTo(missing);
    EXPECT_TRUE(drain(decoder).empty());
    ASSERT_TRUE(decoder.getState().error);
    EXPECT_EQ(decoder.getState().error->source, StreamErrorSource::HTTP_STREAM);
  }
  std::filesystem::remove(path);
}

TEST(DsdPlayback, ActiveVolumeIsRefusedBeforeEmittingDsd) {
  for (auto format : {DSD_U8, DOP24_LE}) {
    auto decoder =
        std::make_shared<ContainerStreamDecoder>(1, dsd(format), BUFFER_SIZE);
    decoder->connectTo(std::make_shared<BytesInput>(dsf()));
    AlsaAudioEmitter output(Config{{"output.alsa.device", "null"}});
    output.setDsdAllowed(false);
    output.connectTo(decoder);
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    auto state = output.getState();
    while (state.state != AudioGraphNodeState::ERROR &&
           std::chrono::steady_clock::now() < deadline) {
      std::this_thread::sleep_for(1ms);
      state = output.getState();
    }
    ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
    ASSERT_TRUE(state.error);
    EXPECT_EQ(state.error->message, DSD_FIXED_VOLUME_ERROR);
  }
}
