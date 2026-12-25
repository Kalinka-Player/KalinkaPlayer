#include "TranscodeRequest.h"

#include "kalinka/transcoder/v1/transcoder.pb.h"

#include <gtest/gtest.h>

namespace transcoder_pb = kalinka::transcoder::v1;

namespace {
transcoder_pb::Open opening(const std::string &uri,
                            const std::string &mime = "audio/flac") {
  transcoder_pb::Open open;
  open.mutable_source()->set_uri(uri);
  open.mutable_source()->set_mime_type(mime);
  open.mutable_output()->set_media_type("audio/flac");
  return open;
}
} // namespace

TEST(TranscodeRequest, TakesEveryScheme) {
  for (const auto &scheme : sourceSchemes())
    EXPECT_TRUE(parseTranscode(opening(scheme + "://host/share/a.flac")))
        << scheme;
}

TEST(TranscodeRequest, CarriesWhatWasAskedFor) {
  auto open = opening("smb://nas/music/100%.flac");
  open.mutable_source()->set_start_offset_ms(1500);
  auto &range = *open.mutable_source()->mutable_frame_range();
  range.set_start_frame(10);
  range.set_end_frame(20);
  range.set_sample_rate_hz(44100);
  open.mutable_source()->set_length_ms(10000);
  open.mutable_source()->set_approximate_start(true);
  open.mutable_source()->mutable_smb()->set_username("me");
  open.mutable_source()->mutable_smb()->set_password("secret");
  open.mutable_output()->set_media_type("audio/wav");
  open.mutable_output()->set_sample_rate_hz(48000);
  open.mutable_output()->set_bits_per_sample(32);

  const auto request = parseTranscode(open);

  ASSERT_TRUE(request) << request.error();
  EXPECT_EQ(request->uri, "smb://nas/music/100%.flac");
  EXPECT_EQ(request->format, AudioFormat::FormatFlac);
  EXPECT_EQ(request->startOffsetMs, 1500u);
  EXPECT_EQ(request->lengthMs, 10000u);
  EXPECT_TRUE(request->approximateStart);
  EXPECT_EQ(request->range->end, 20u);
  EXPECT_EQ(request->smb.password, "secret");
  EXPECT_EQ(request->output.codec, OutputCodec::Wav);
  EXPECT_EQ(request->output.sampleRate, 48000u);
  EXPECT_EQ(request->output.channels, std::nullopt);
  EXPECT_EQ(request->output.bits, 32u);
}

TEST(TranscodeRequest, TakesEveryMediaTypeItNames) {
  for (const auto codec :
       {OutputCodec::Flac, OutputCodec::Wav, OutputCodec::Vorbis}) {
    auto open = opening("file:///a.flac");
    open.mutable_output()->set_media_type(mediaTypeOf(codec));
    open.mutable_output()->set_max_sample_rate_hz(48000);
    const auto request = parseTranscode(open);
    ASSERT_TRUE(request) << request.error();
    EXPECT_EQ(request->output.codec, codec);
    EXPECT_EQ(request->output.maxSampleRate, 48000u);
  }
}

TEST(TranscodeRequest, ADeviceMayTakeMoreThanIsEverMade) {
  auto open = opening("file:///a.flac");
  auto &output = *open.mutable_output();
  output.set_max_sample_rate_hz(3072000);
  for (const unsigned rate : {48000u, 3072000u})
    output.add_sample_rates_hz(rate);
  const auto request = parseTranscode(open);
  ASSERT_TRUE(request) << request.error();
  EXPECT_EQ(request->output.maxSampleRate, 768000u);
  EXPECT_EQ(request->output.sampleRates, std::vector{48000u});
}

TEST(TranscodeRequest, TakesTheRenderersDsdSettings) {
  auto open = opening("file:///a.dsf", "audio/dsd");
  const auto unset = parseTranscode(open);
  ASSERT_TRUE(unset) << unset.error();
  EXPECT_EQ(unset->output.dsd.rateMultiple, std::nullopt);
  EXPECT_EQ(unset->output.dsd.filter, std::nullopt);
  EXPECT_EQ(unset->output.dsd.gainDb, 2.8);

  auto &dsd = *open.mutable_output()->mutable_dsd();
  dsd.set_pcm_rate("2x");
  dsd.set_filter("50k");
  dsd.set_gain("6");
  const auto request = parseTranscode(open);
  ASSERT_TRUE(request) << request.error();
  EXPECT_EQ(request->output.dsd.rateMultiple, 2u);
  EXPECT_EQ(request->output.dsd.filter, DsdFilter::Cut50k);
  EXPECT_EQ(request->output.dsd.gainDb, 6.0);

  dsd.set_filter("40k");
  EXPECT_FALSE(parseTranscode(open));
}

TEST(TranscodeRequest, FindsTheFormatOfAnUndeclaredFileWhateverItsName) {
  for (const auto *uri :
       {"smb://nas/music/Track #1.flac", "file:///music/Why? Because #2.flac"})
    EXPECT_TRUE(parseTranscode(opening(uri, ""))) << uri;
}

TEST(TranscodeRequest, RefusesSourcesItCannotRead) {
  for (const auto *uri :
       {"", "/etc/passwd", "ftp://host/a.flac", "tone://left", "FILE:///a.flac",
        "smb://nas", "smb://nas/music", "smb://nas/music/", "smb:///music/a"})
    EXPECT_FALSE(parseTranscode(opening(uri))) << uri;
  EXPECT_FALSE(parseTranscode(opening("file:///a.txt", "text/plain")));
  EXPECT_FALSE(parseTranscode(
      opening("http://host/live", "application/vnd.kalinka.pcm")));
  auto empty = opening("file:///a.flac");
  empty.mutable_source()->set_length_ms(0);
  EXPECT_FALSE(parseTranscode(empty));
  EXPECT_FALSE(
      parseTranscode(opening("file:///a.mpd", "application/dash+xml")));
}

TEST(TranscodeRequest, RefusesCredentialsInAUriWithoutRepeatingThem) {
  for (const auto *uri : {"smb://me:hunter2@nas/music/a.flac",
                          "smb://me:hunter2#?@nas/music/a.flac",
                          "http://me:hunter2@host/a.flac"}) {
    const auto request = parseTranscode(opening(uri));
    ASSERT_FALSE(request) << uri;
    EXPECT_FALSE(request.error().contains("hunter2"));
  }
  EXPECT_TRUE(parseTranscode(opening("smb://nas/music/me@home.flac")));
}

TEST(TranscodeRequest, RefusesOutputsNoEncoderMakes) {
  const auto refused = [](auto &&change) {
    auto open = opening("file:///a.flac");
    change(*open.mutable_output());
    return !parseTranscode(open);
  };
  EXPECT_TRUE(refused([](auto &out) { out.set_media_type("audio/mpeg"); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_media_type(""); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_sample_rate_hz(1); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_sample_rate_hz(1000000); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_max_sample_rate_hz(1); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_channels(3); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_bits_per_sample(20); }));
  EXPECT_TRUE(refused([](auto &out) { out.set_bits_per_sample(32); }));
  EXPECT_FALSE(refused([](auto &out) { out.set_bits_per_sample(24); }));
}
