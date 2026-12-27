#include "Transcode.h"

#include "DashTestData.h"
#include "FramePlan.h"
#include "LocalHttpServer.h"
#include "CapturedLog.h"
#include "SigmaDelta.h"
#include "Signals.h"
#include "TestAudio.h"

#include <algorithm>
#include <future>
#include <thread>

using namespace std::chrono_literals;

namespace {
constexpr size_t kWavHeader = 44;

uint32_t wavDataSize(const Bytes &wav) {
  uint32_t size;
  std::memcpy(&size, wav.data() + kWavHeader - 4, 4);
  return size;
}
} // namespace

TEST(Transcode, FlacToFlacKeepsEverySample) {
  const auto source = decodeFlac(testFile("tone440.flac"));
  const auto out = decodeFlac(
      transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac)));

  EXPECT_EQ(out.info.format, source.info.format);
  EXPECT_EQ(out.info.streamSize, source.info.streamSize);
  EXPECT_EQ(out.pcm, source.pcm);
}

TEST(Transcode, ReportsSeekTimeWithoutTheSourceAddress) {
  CapturedLog log;
  auto request = fileRequest(testData("ladder.flac"), FormatFlac);
  request.startOffsetMs = 1000;
  const Transcode stream(request, {});
  const auto lines = log.str();
  EXPECT_NE(lines.find("Decoder seek to 1000 ms took "), std::string::npos);
  EXPECT_EQ(lines.find(request.uri), std::string::npos);
}

TEST(Transcode, EveryRunGivesTheSameBytes) {
  auto request = fileRequest(testData("ladder.mp3"), FormatMpeg);
  request.output.sampleRate = 32000;
  request.output.bits = 16;
  EXPECT_EQ(transcodeAll(request), transcodeAll(request));
}

TEST(Transcode, StatesTheLengthOfWhatItPutsOut) {
  for (const auto &[name, format] : {std::pair{"ladder.flac", FormatFlac},
                                     {"ladder.mp3", FormatMpeg},
                                     {"ladder.ogg", FormatVorbis},
                                     {"ladder.mpc", FormatMusepack}}) {
    SCOPED_TRACE(name);
    auto request = fileRequest(testData(name), format);
    request.output.sampleRate = 48000;
    for (const size_t offset : {0, 1000}) {
      SCOPED_TRACE(offset);
      request.startOffsetMs = offset;
      const auto out = decodeFlac(transcodeAll(request));
      EXPECT_EQ(out.info.format.sampleRate, 48000u);
      const auto frames =
          out.pcm.size() / 2 / sampleSize(out.info.format.sampleFormat);
      EXPECT_GT(frames, 0u);
      EXPECT_NEAR(double(out.info.streamSize), double(frames), 2);
    }
  }
}

TEST(Transcode, StatesTheExactLengthOfConvertedDsd) {
  ScratchDir dir;
  for (const unsigned rate : {2822400u, 3072000u}) {
    const std::vector<double> silence(rate / 2);
    const auto bits = harness::SigmaDelta(7, 64).modulate(silence);
    auto request = fileRequest(
        dir.write("a.dsf", harness::dsfFile(std::vector{bits, bits}, rate)),
        FormatDsd);
    request.output.codec = OutputCodec::Wav;
    for (const unsigned wanted : {11025u, 44100u, 88200u})
      for (const size_t offset : {0, 333}) {
        SCOPED_TRACE(std::to_string(rate) + " to " + std::to_string(wanted) +
                     " from " + std::to_string(offset));
        request.output.sampleRate = wanted;
        request.startOffsetMs = offset;
        const auto wav = transcodeAll(request);
        EXPECT_EQ(wavDataSize(wav), wav.size() - kWavHeader);
      }
  }
}

TEST(Transcode, LeavesALengthItsDecoderOnlyEstimatesUnstated) {
  auto request = fileRequest(testData("aac/tones.aac"), FormatAdts);
  EXPECT_EQ(decodeFlac(transcodeAll(request)).info.streamSize, 0u);

  request.output.codec = OutputCodec::Wav;
  const auto wav = transcodeAll(request);
  EXPECT_EQ(wavDataSize(wav), 0xffffffffu);

  ScratchDir dir;
  auto again = fileRequest(dir.write("open.wav", wav), FormatWav);
  EXPECT_EQ(decodeFlac(transcodeAll(again)).pcm,
            Bytes(wav.begin() + kWavHeader, wav.end()));
}

TEST(Transcode, AMonoTrackPlaysOnTheRenderersOwnFlacDecoder) {
  auto request = fileRequest(testData("mono.ogg"), FormatVorbis);
  const auto flac = decodeFlac(transcodeAll(request));
  EXPECT_EQ(flac.info.format.channels, 1u);

  request.output.codec = OutputCodec::Wav;
  const auto wav = transcodeAll(request);
  EXPECT_EQ(flac.pcm, Bytes(wav.begin() + kWavHeader, wav.end()));
}

TEST(Transcode, StartsAtAnOffsetAndStopsAtARange) {
  const auto whole = decodeFlac(testFile("tone440.flac"));
  const size_t frame =
      whole.info.format.channels * sampleSize(whole.info.format.sampleFormat);
  const auto rate = whole.info.format.sampleRate;

  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  request.startOffsetMs = 500;
  EXPECT_EQ(decodeFlac(transcodeAll(request)).pcm,
            Bytes(whole.pcm.begin() + long(rate / 2 * frame), whole.pcm.end()));

  request.startOffsetMs = 0;
  request.range = FrameRange{1000, 9000, rate};
  const auto cut = decodeFlac(transcodeAll(request));
  EXPECT_EQ(cut.info.streamSize, 8000u);
  EXPECT_EQ(cut.pcm, Bytes(whole.pcm.begin() + long(1000 * frame),
                           whole.pcm.begin() + long(9000 * frame)));
}

TEST(Transcode, SaysHowLateARunCanStart) {
  for (const auto &[name, format] : {std::pair{"ladder.flac", FormatFlac},
                                     {"ladder.mp3", FormatMpeg},
                                     {"ladder.ogg", FormatVorbis},
                                     {"ladder.mpc", FormatMusepack}}) {
    SCOPED_TRACE(name);
    auto request = fileRequest(testData(name), format);
    const auto last = Transcode(request, {}).description().lastStartOffsetMs;
    ASSERT_TRUE(last);
    request.startOffsetMs = *last;
    EXPECT_EQ(Transcode(request, {}).description().lastStartOffsetMs, last);
    request.startOffsetMs = *last + 1;
    EXPECT_THROW(Transcode(request, {}), std::runtime_error);
  }
}

TEST(Transcode, SaysWhenItsSourceOnlyRunsFromTheStart) {
  LocalHttpServer server(testFile("tone440.flac"));
  TranscodeRequest request;
  request.format = FormatFlac;
  request.uri = server.url("/ranged");
  EXPECT_TRUE(Transcode(request, {}).description().lastStartOffsetMs);
  request.uri = server.url("/whole");
  EXPECT_FALSE(Transcode(request, {}).description().lastStartOffsetMs);
}

TEST(Transcode, TakesAFragmentAndNoMore) {
  const auto whole = decodeFlac(testFile("tone440.flac"));
  const size_t frame =
      whole.info.format.channels * sampleSize(whole.info.format.sampleFormat);
  const auto rate = whole.info.format.sampleRate;
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  request.startOffsetMs = 500;
  request.lengthMs = 200;

  const auto cut = decodeFlac(transcodeAll(request));
  const auto from = whole.pcm.begin() + long(rate / 2 * frame);
  EXPECT_EQ(cut.info.streamSize, rate / 5);
  EXPECT_EQ(cut.pcm, Bytes(from, from + long(rate / 5 * frame)));
  EXPECT_EQ(Transcode(request, {}).description().durationMs, 200u);

  request.output.sampleRate = 48000;
  request.output.channels = 1;
  request.output.codec = OutputCodec::Wav;
  EXPECT_EQ(wavDataSize(transcodeAll(request)),
            9600u * whole.info.format.bitsPerSample / 8);
}

TEST(Transcode, AFragmentOfAnyFormatIsAsLongAsAsked) {
  for (const auto &[name, format] : {std::pair{"ladder.flac", FormatFlac},
                                     {"ladder.mp3", FormatMpeg},
                                     {"ladder.ogg", FormatVorbis},
                                     {"ladder.mpc", FormatMusepack}}) {
    for (const bool approximate : {false, true}) {
      SCOPED_TRACE(name + std::string(approximate ? ", near" : ", exact"));
      auto request = fileRequest(testData(name), format);
      request.startOffsetMs = 500;
      request.lengthMs = 1000;
      request.approximateStart = approximate;
      request.output.sampleRate = 48000;
      const auto out = decodeFlac(transcodeAll(request));
      EXPECT_NEAR(double(out.pcm.size()) / out.info.format.channels /
                      sampleSize(out.info.format.sampleFormat),
                  48000, 2);
      // One that starts only nearby cannot say what is left from there.
      EXPECT_EQ(Transcode(request, {}).description().durationMs.has_value(),
                !approximate || format != FormatMpeg);
    }
  }
}

TEST(Transcode, AFragmentPastTheEndIsWhatIsLeft) {
  const auto whole = decodeFlac(testFile("tone440.flac")).info;
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  request.startOffsetMs = *whole.durationMs() - 100;
  request.lengthMs = 10000;
  EXPECT_EQ(Transcode(request, {}).description().durationMs, 100u);
  EXPECT_EQ(decodeFlac(transcodeAll(request)).info.streamSize,
            whole.format.sampleRate / 10);
}

TEST(Transcode, ReadsDashOverHttp) {
  LocalHttpServer server(dashFixtures(24));
  TranscodeRequest request;
  request.uri = server.url("/manifest.mpd");
  request.format = FormatDash;

  const auto out = decodeFlac(transcodeAll(request));

  EXPECT_EQ(out.info.format.sampleRate, 96000u);
  EXPECT_EQ(out.pcm, rampPcm(24));
}

TEST(Transcode, ConvertsDsd) {
  const unsigned rate = 2822400;
  const auto bits = harness::SigmaDelta(7, 64).modulate(
      harness::sine(1000, rate, rate / 2, 0.5));
  ScratchDir dir;
  const auto path =
      dir.write("tone.dsf", harness::dsfFile(std::vector{bits, bits}, rate));

  for (const auto wanted : {0u, 88200u, 48000u}) {
    SCOPED_TRACE(wanted);
    auto request = fileRequest(path, FormatDsd);
    if (wanted)
      request.output.sampleRate = wanted;
    const auto out = decodeFlac(transcodeAll(request));
    const auto expectedRate = wanted ? wanted : 176400u;
    EXPECT_EQ(out.info.format.sampleRate, expectedRate);
    EXPECT_EQ(out.info.format.bitsPerSample, 24u);
    EXPECT_NEAR(double(out.pcm.size()) / 8, expectedRate / 2.0, 200);
    int32_t peak = 0;
    for (size_t i = 0; i + 4 <= out.pcm.size(); i += 4) {
      int32_t sample;
      std::memcpy(&sample, out.pcm.data() + i, 4);
      peak = std::max(peak, sample);
    }
    EXPECT_GT(peak, 1 << 21);
  }
}

TEST(Transcode, ConvertsEachDsdTrackAsItWasAsked) {
  const unsigned rate = 2822400;
  const auto bits = harness::SigmaDelta(7, 64).modulate(
      harness::sine(1000, rate, rate / 4, 0.25));
  ScratchDir dir;
  auto request = fileRequest(
      dir.write("tone.dsf", harness::dsfFile(std::vector{bits, bits}, rate)),
      FormatDsd);
  request.output.codec = OutputCodec::Wav;
  request.output.bits = 32;
  const auto peakWith = [&](double gainDb) {
    request.output.dsd.gainDb = gainDb;
    const auto wav = transcodeAll(request);
    int32_t peak = 0;
    for (size_t at = kWavHeader; at + 4 <= wav.size(); at += 4) {
      int32_t sample;
      std::memcpy(&sample, wav.data() + at, 4);
      peak = std::max(peak, sample);
    }
    return double(peak);
  };
  EXPECT_NEAR(peakWith(6) / peakWith(0), 1.995, 0.01);

  request.output.dsd.rateMultiple = 2;
  EXPECT_EQ(Transcode(request, {}).description().output.sampleRate, 88200u);
  request.output.dsd.filter = DsdFilter::Wide;
  EXPECT_TRUE(Transcode(request, {})
                  .description()
                  .path.steps[0]
                  .summary.contains("wide filter"));
  request.output.sampleRate = 48000;
  const auto resampled = Transcode(request, {}).description();
  EXPECT_EQ(resampled.output.sampleRate, 48000u);
  EXPECT_TRUE(resampled.path.steps[0].summary.contains("88.2 kHz"));
}

TEST(Transcode, AnUnreadableSourceSaysSo) {
  EXPECT_THROW(Transcode(fileRequest("/nonexistent.flac", FormatFlac), {}),
               std::runtime_error);
  ScratchDir dir;
  const auto junk = dir.write("junk.flac", Bytes(5000, 0x55));
  EXPECT_THROW(transcodeAll(fileRequest(junk, FormatFlac)), std::runtime_error);
}

TEST(Transcode, ASourceThatBreaksOffFailsRatherThanEnding) {
  std::ifstream file(testFile("tone440.flac"), std::ios::binary);
  Bytes flac{std::istreambuf_iterator<char>(file), {}};
  std::fill(flac.begin() + long(flac.size() / 2), flac.end(), 0);
  ScratchDir dir;
  EXPECT_THROW(
      transcodeAll(fileRequest(dir.write("cut.flac", flac), FormatFlac)),
      std::runtime_error);
}

TEST(Transcode, AStopCutsAWaitShort) {
  LocalHttpServer server(testFile("tone440.flac"));
  TranscodeRequest request;
  request.uri = server.url("/stall");
  request.format = FormatFlac;
  std::stop_source stop;
  std::jthread later([&] {
    std::this_thread::sleep_for(200ms);
    stop.request_stop();
  });
  const auto began = std::chrono::steady_clock::now();

  EXPECT_THROW(
      {
        Transcode transcode(request, stop.get_token());
        Bytes out;
        while (transcode.next(out, {})) {
        }
      },
      Transcode::Cancelled);
  EXPECT_LT(std::chrono::steady_clock::now() - began, 5s);
}

TEST(Transcode, DescribesWhatItReadsAndPutsOut) {
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  request.startOffsetMs = 500;
  const Transcode untouched(request, {});
  const auto whole = decodeFlac(testFile("tone440.flac")).info;
  EXPECT_EQ(untouched.description().source, whole.format);
  EXPECT_EQ(untouched.description().durationMs, *whole.durationMs() - 500);
  const auto &sent = untouched.description().path.steps;
  ASSERT_EQ(sent.size(), 2u);
  EXPECT_EQ(sent[0].kind, "encode");
  EXPECT_EQ(sent[0].name, "Encoding");
  EXPECT_EQ(sent[0].summary, "FLAC, lossless");
  EXPECT_TRUE(sent[0].bitPerfect);
  EXPECT_EQ(sent[1].kind, "sent");
  EXPECT_TRUE(sent[1].summary.starts_with("FLAC, 44.1 kHz"));
  EXPECT_TRUE(sent[1].bitPerfect);

  request.output.sampleRate = 48000;
  request.output.bits = 24;
  const Transcode converted(request, {});
  EXPECT_EQ(converted.description().output.sampleRate, 48000u);
  EXPECT_EQ(converted.description().output.bits, 24u);
  EXPECT_EQ(converted.description().path.steps.back().summary,
            "FLAC, 48 kHz, 24-bit");
  request.output.codec = OutputCodec::Wav;
  const auto asPcm = Transcode(request, {}).description().path.steps;
  EXPECT_EQ(asPcm.back().summary, "PCM, 48 kHz, 24-bit");
  EXPECT_TRUE(std::ranges::none_of(
      asPcm, [](const auto &step) { return step.kind == "encode"; }));
}

TEST(Transcode, DescribesDsdByItsConversion) {
  ScratchDir dir;
  const std::vector<double> silence(2822400 / 4);
  const auto bits = harness::SigmaDelta(7, 64).modulate(silence);
  const Transcode run(
      fileRequest(dir.write("a.dsf",
                            harness::dsfFile(std::vector{bits, bits}, 2822400)),
                  FormatDsd),
      {});
  const auto &steps = run.description().path.steps;
  EXPECT_EQ(run.description().source.dsdSampleRate, 2822400u);
  ASSERT_GE(steps.size(), 3u);
  EXPECT_EQ(steps[0].kind, "dsd_to_pcm");
  EXPECT_EQ(steps[steps.size() - 3].kind, "integer");
  EXPECT_EQ(steps[steps.size() - 2].kind, "encode");
  EXPECT_EQ(steps.back().kind, "sent");
}

TEST(Transcode, ALimitLowersOnlyWhatIsAboveIt) {
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  const auto rateUnder = [&](unsigned limit) {
    request.output.maxSampleRate = limit;
    return Transcode(request, {}).description().output.sampleRate;
  };
  const auto own = decodeFlac(testFile("tone440.flac")).info.format.sampleRate;
  EXPECT_EQ(rateUnder(192000), own);
  EXPECT_EQ(rateUnder(own), own);
  EXPECT_EQ(rateUnder(22050), 22050u);
  request.output.sampleRate = 48000;
  EXPECT_EQ(rateUnder(22050), 48000u);
}

TEST(Transcode, ARateTheOutputDoesNotTakeBecomesTheClosestItDoes) {
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  const auto rateAmong = [&](std::optional<unsigned> asked,
                             std::vector<unsigned> taken) {
    request.output.sampleRate = asked;
    request.output.sampleRates = std::move(taken);
    return Transcode(request, {}).description().output.sampleRate;
  };
  const auto own = decodeFlac(testFile("tone440.flac")).info.format.sampleRate;
  EXPECT_EQ(rateAmong({}, {own, 96000}), own);
  EXPECT_EQ(rateAmong(88200, {44100, 48000, 96000}), 44100u);
  EXPECT_EQ(rateAmong(192000, {44100, 48000, 96000}), 96000u);
  EXPECT_EQ(rateAmong(44100, {11025, 48000}), 48000u);
  EXPECT_EQ(rateAmong(176400, {32000, 48000}), 48000u);
  EXPECT_EQ(rateAmong(48000, {}), 48000u);
  request.output.maxSampleRate = 48000;
  EXPECT_EQ(rateAmong({}, {48000, 96000}), 48000u);
}

TEST(Transcode, DsdIsConvertedStraightToALimitItCanReach) {
  ScratchDir dir;
  const std::vector<double> silence(2822400 / 4);
  const auto bits = harness::SigmaDelta(7, 64).modulate(silence);
  auto request = fileRequest(
      dir.write("a.dsf", harness::dsfFile(std::vector{bits, bits}, 2822400)),
      FormatDsd);
  struct Case {
    unsigned limit, rate;
    const char *conversion;
  };
  for (const auto &[limit, rate, conversion] :
       {Case{48000, 48000, "176.4 kHz"}, Case{88200, 88200, "88.2 kHz"},
        Case{192000, 176400, "176.4 kHz"}, Case{352800, 176400, "176.4 kHz"}}) {
    SCOPED_TRACE(limit);
    request.output.maxSampleRate = limit;
    const auto described = Transcode(request, {}).description();
    EXPECT_EQ(described.output.sampleRate, rate);
    EXPECT_TRUE(described.path.steps[0].summary.contains(conversion));
  }
}

TEST(Transcode, EncodesToVorbisAndSaysSo) {
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  request.output.codec = OutputCodec::Vorbis;
  const auto source = decodeFlac(testFile("tone440.flac"));
  const auto out = decodeVorbis(transcodeAll(request));
  EXPECT_EQ(out.info.format.sampleRate, source.info.format.sampleRate);
  EXPECT_EQ(out.pcm.size() / 2 / out.info.format.channels,
            source.info.streamSize);
  const auto steps = Transcode(request, {}).description().path.steps;
  ASSERT_GE(steps.size(), 2u);
  EXPECT_EQ(steps[steps.size() - 2].summary,
            "Ogg Vorbis, lossy, about 256 kbit/s");
  EXPECT_FALSE(steps[steps.size() - 2].bitPerfect);
  EXPECT_EQ(steps.back().summary, "Ogg Vorbis, 44.1 kHz");
}

TEST(Continuous, RationalAnchorIsBeforeHistoryAndAligned) {
  const auto plan = FramePlan::seek(48001, 44100, 48000, 4096);
  EXPECT_EQ(plan.input, 39984u);
  EXPECT_EQ(plan.output, 43520u);
  EXPECT_EQ(plan.discard, 4481u);
  EXPECT_THROW(FramePlan::seek(UINT64_MAX, 48000, 44100, 0),
               std::overflow_error);
}

TEST(Continuous, UnalignedDsdJoinIsOneConversionIncludingFilterTail) {
  ScratchDir dir;
  for (const unsigned rate : {2822400u, 5644800u}) {
    auto left = harness::SigmaDelta(7, 64).modulate(
        harness::sine(1000, rate, rate / 2, 0.5));
    auto right = harness::SigmaDelta(7, 64).modulate(
        harness::sine(1700, rate, rate / 2, 0.3));
    const auto track = [&](const char *name, size_t from, size_t to) {
      const std::vector<std::vector<uint8_t>> bits{
          {left.begin() + from, left.begin() + to},
          {right.begin() + from, right.begin() + to}};
      return fileRequest(dir.write(name, harness::dsfFile(bits, rate)),
                         FormatDsd);
    };
    for (const auto split : {20001u * 8, 20000u * 8}) {
      auto first = track("a.dsf", 0, split);
      auto second = track("b.dsf", split, left.size());
      auto whole = track("whole.dsf", 0, left.size());
      for (const auto &[codec, hz] : {std::pair{OutputCodec::Flac, 176400u},
                                      std::pair{OutputCodec::Flac, 48000u},
                                      std::pair{OutputCodec::Vorbis, 44100u},
                                      std::pair{OutputCodec::Vorbis, 48000u}}) {
        SCOPED_TRACE(::testing::Message()
                     << rate << " Hz, " << split << " bits, "
                     << mediaTypeOf(codec) << " at " << hz);
        whole.output.codec = codec;
        whole.output.sampleRate = hz;
        if (rate == 5644800) {
          whole.output.dsd.filter =
              hz == 48000 ? DsdFilter::Wide : DsdFilter::Cut50k;
          whole.output.dsd.gainDb = hz == 48000 ? 0 : 6;
        }
        first.output = whole.output;
        first.occurrence = 1;
        const auto decode = [codec](const Bytes &wire) {
          return codec == OutputCodec::Flac ? decodeFlac(wire)
                                            : decodeVorbis(wire);
        };
        const auto reference = decode(transcodeAll(whole));
        std::vector<Crossing> crossings;
        std::shared_ptr<Playback> playback;
        playback = std::make_shared<Playback>(1, [&](const Crossing &event) {
          crossings.push_back(event);
          if (event.occurrence)
            playback->offer(2, {0, 3});
        });
        playback->offer(1, {2, 2, second});
        playback->offer(1, {0, 1});
        Transcode run(first, {}, playback);
        Bytes bytes;
        while (run.next(bytes, {})) {
        }
        const auto result = decode(bytes);
        ASSERT_EQ(crossings.size(), 2);
        EXPECT_EQ(crossings.front().occurrence, 2u);
        EXPECT_TRUE(crossings.front().lastStartOffsetMs.has_value());
        EXPECT_EQ(crossings.back().frame, hz / 2);
        const auto width = 2 * sampleSize(result.info.format.sampleFormat);
        EXPECT_EQ(result.pcm.size(), hz / 2 * width);
        EXPECT_EQ(result.pcm, reference.pcm);
        for (const auto delta : {0u, 1u, 4095u, 10000u}) {
          auto seek = second;
          seek.output = first.output;
          seek.inputFrame = split / 8;
          seek.history.push_back(first);
          seek.outputFrame = delta;
          const auto suffix = decode(transcodeAll(seek));
          const auto at = (crossings.front().frame + delta) * width;
          EXPECT_EQ(suffix.pcm.size(), reference.pcm.size() - at);
          if (codec == OutputCodec::Vorbis)
            continue;
          EXPECT_EQ(suffix.pcm,
                    Bytes(reference.pcm.begin() + at, reference.pcm.end()));
          if (delta == 1) {
            seek.generation = 2;
            seek.historyByRate[hz] = 701;
            const auto warm = decodeFlac(transcodeAll(seek));
            EXPECT_EQ(warm.pcm, Bytes(reference.pcm.begin() + at - 701 * width,
                                      reference.pcm.end()));
          }
        }
        EXPECT_FALSE(std::equal(result.pcm.begin() + width, result.pcm.end(),
                                reference.pcm.begin()));
      }
    }
  }
}

TEST(Continuous, SeeksMatchTheDrainedReferenceAtTheRequestedFrame) {
  for (const unsigned rate : {44100u, 48000u, 96000u}) {
    auto request = fileRequest(testData("ladder.flac"), FormatFlac);
    request.output.sampleRate = rate;
    request.output.codec = OutputCodec::Wav;
    request.output.bits = 24;
    const auto whole = transcodeAll(request);
    const size_t frames = (whole.size() - kWavHeader) / 6;
    for (const size_t target :
         std::vector<size_t>{0, 1, 4095, 4096, 4097, 48001, 47999, 48000,
                             103337, frames - 1, frames}) {
      SCOPED_TRACE(std::to_string(rate) + " at " + std::to_string(target));
      request.outputFrame = target;
      const auto cut = transcodeAll(request);
      ASSERT_EQ(cut.size(), whole.size() - target * 6);
      EXPECT_TRUE(std::equal(cut.begin() + kWavHeader, cut.end(),
                             whole.begin() + kWavHeader + target * 6));
    }
  }
}

TEST(Continuous, HistoryIsLimitedToAvailableStereoMusic) {
  auto request = fileRequest(testData("ladder.flac"), FormatFlac);
  request.outputFrame = 31;
  request.historyByRate[22050] = 7100;
  EXPECT_EQ(Transcode(request, {}).description().historyFrames, 0u);
  request.generation = 1;
  const auto source = decodeFlac(testData("ladder.flac"));
  for (const auto begin : {0u, 44099u}) {
    request.inputFrame = begin;
    EXPECT_EQ(Transcode(request, {}).description().historyFrames, 31u);
    EXPECT_EQ(decodeFlac(transcodeAll(request)).pcm, source.pcm);
  }
  request.inputFrame = 0;
  request.output.channels = 1;
  EXPECT_EQ(Transcode(request, {}).description().historyFrames, 0u);
  request.output.channels = 2;
  request.output.sampleRate = 48000;
  EXPECT_EQ(Transcode(request, {}).description().historyFrames, 0u);
  request.output.sampleRate.reset();
  request.output.codec = OutputCodec::Wav;
  EXPECT_EQ(Transcode(request, {}).description().historyFrames, 0u);
}

TEST(Continuous, SeekInCueRangeOnlyAddsItsStartOnce) {
  auto request = fileRequest(testData("ladder.flac"), FormatFlac);
  request.range = FrameRange{1137, 130001, 22050};
  request.output.sampleRate = 48000;
  request.output.codec = OutputCodec::Wav;
  request.output.bits = 24;
  const auto whole = transcodeAll(request);
  request.startOffsetMs = 1001;
  request.lengthMs = 200;
  const auto cut = transcodeAll(request);
  ASSERT_EQ(cut.size(), kWavHeader + 9600u * 6);
  EXPECT_TRUE(std::equal(cut.begin() + kWavHeader, cut.end(),
                         whole.begin() + kWavHeader + 48048u * 6));
  request.outputFrame = 1;
  EXPECT_THROW(Transcode(request, {}), std::invalid_argument);
  request.startOffsetMs = 0;
  request.outputFrame = 300000;
  EXPECT_THROW(Transcode(request, {}), std::runtime_error);
}

TEST(Continuous, AHalfFrameAtEofRoundsTheSameAfterASeek) {
  ScratchDir dir;
  for (const auto &[rate, end, target] :
       {std::tuple{48000u, 71440u, 52508u}, {96000u, 60000u, 22050u}}) {
    auto input = fileRequest(testData("ladder.flac"), FormatFlac);
    input.output.sampleRate = rate;
    auto request = fileRequest(dir.write("input.flac", transcodeAll(input)),
                               FormatFlac);
    request.range = FrameRange{0, end, rate};
    request.output.sampleRate = 44100;
    request.output.codec = OutputCodec::Wav;
    request.output.bits = 24;
    const auto reference = transcodeAll(request);
    ASSERT_EQ(wavDataSize(reference), reference.size() - kWavHeader);
    request.outputFrame = target;
    const auto part = transcodeAll(request);
    EXPECT_EQ(wavDataSize(part), part.size() - kWavHeader);
    EXPECT_EQ(part.size(), reference.size() - target * 6);
    EXPECT_TRUE(std::equal(part.begin() + kWavHeader, part.end(),
                           reference.begin() + kWavHeader + target * 6,
                           reference.end()));
  }
}

TEST(Continuous, PausedJoinDoesNotConsumeTheSuccessorUntilResume) {
  Playback playback(1, [](const Crossing &) {});
  playback.pause(true);
  playback.offer(1, {2, 1});
  std::stop_source stop;
  auto next = std::async(std::launch::async,
                         [&] { return playback.take(stop.get_token()); });
  EXPECT_EQ(next.wait_for(20ms), std::future_status::timeout);
  playback.offer(1, {3, 2});
  playback.pause(false);
  ASSERT_EQ(next.wait_for(1s), std::future_status::ready);
  EXPECT_EQ(next.get().occurrence, 3u);
  stop.request_stop();
  EXPECT_THROW(playback.take(stop.get_token()), Transcode::Cancelled);
}

TEST(Continuous, AReaderLeavingDuringSuccessorOpenInterruptsTheWait) {
  LocalHttpServer stalled(testFile("tone440.flac"));
  auto first = fileRequest(testFile("tone440.flac"), FormatFlac);
  first.occurrence = 1;
  auto next = first;
  next.uri = stalled.url("/silent-once");
  auto playback = std::make_shared<Playback>(1, [](const Crossing &) {
    ADD_FAILURE() << "An abandoned reader cannot commit a boundary";
  });
  playback->offer(1, {2, 1, next});
  Transcode run(first, {}, playback);
  const auto start = std::chrono::steady_clock::now();
  const auto connected = [&] { return !stalled.requestsTo("/silent-once"); };
  Bytes bytes;
  EXPECT_THROW(while (run.next(bytes, {}, connected)) {}, std::runtime_error);
  EXPECT_EQ(stalled.requestsTo("/silent-once"), 1u);
  EXPECT_LT(std::chrono::steady_clock::now() - start, 3s);
}

TEST(Continuous, SeeksOnEitherSideOfAPhasePeriodMatchTheOriginal) {
  ScratchDir dir;
  for (const auto &[from, to] : {std::pair{44100u, 48000u},
                                 {48000u, 44100u},
                                 {192000u, 48000u},
                                 {192000u, 44100u}}) {
    auto input = fileRequest(testData("ladder.flac"), FormatFlac);
    input.output.sampleRate = from;
    auto request = fileRequest(dir.write("input.flac", transcodeAll(input)),
                               FormatFlac);
    request.output.sampleRate = to;
    request.output.codec = OutputCodec::Wav;
    request.output.bits = 24;
    const auto reference = transcodeAll(request);
    for (const auto target : {to - 1, to, to + 1, 48001u, 120403u}) {
      SCOPED_TRACE(std::to_string(from) + " to " + std::to_string(to) +
                   " at " + std::to_string(target));
      request.outputFrame = target;
      request.lengthMs = 100;
      const auto part = transcodeAll(request);
      ASSERT_EQ(part.size(), kWavHeader + to / 10 * 6);
      ASSERT_LE(part.size() + target * 6, reference.size());
      EXPECT_TRUE(std::equal(part.begin() + kWavHeader, part.end(),
                             reference.begin() + kWavHeader + target * 6));
    }
  }
}

TEST(Transcode, RebuildsResamplerPhaseAcrossSeventeenTinyPredecessors) {
  auto whole = fileRequest(testFile("tone440.flac"), FormatFlac);
  whole.output.sampleRate = 48000;
  const auto reference = decodeFlac(transcodeAll(whole));
  auto part = whole;
  constexpr unsigned boundary = 17 * 441;
  const auto frames = decodeFlac(testFile("tone440.flac")).info.streamSize;
  part.range = FrameRange{boundary, frames, 44100};
  part.inputFrame = boundary;
  part.outputFrame = 1;
  for (unsigned begin = 0; begin < boundary; begin += 441) {
    auto previous = whole;
    previous.inputFrame = begin;
    previous.range = FrameRange{begin, begin + 441, 44100};
    part.history.push_back(previous);
  }
  EXPECT_GT(Transcode(part, {}).description().seekHistoryFrames, boundary);
  const auto result = decodeFlac(transcodeAll(part));
  const auto width = reference.info.format.channels *
                     sampleSize(reference.info.format.sampleFormat);
  const auto start = (17 * 480 + 1) * width;
  EXPECT_EQ(result.pcm, Bytes(reference.pcm.begin() + start, reference.pcm.end()));
  part.history.erase(part.history.begin());
  EXPECT_THROW(Transcode(part, {}), std::runtime_error);
}

TEST(Transcode, CancellationAfterInputAttachmentUnwindsTheReader) {
  auto request = fileRequest(testFile("tone440.flac"), FormatFlac);
  std::stop_source stop;
  const auto cancel = [&](const TranscodeRequest &source) {
    auto opened = openInput(source);
    stop.request_stop();
    return opened;
  };
  EXPECT_THROW(Transcode(request, stop.get_token(), {}, cancel),
               Transcode::Cancelled);
}
