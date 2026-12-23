#include "TranscoderSession.h"

#include "kalinka/renderer/v1/renderer.pb.h"

#include <gtest/gtest.h>

#include <vector>

namespace renderer_pb = kalinka::renderer::v1;

namespace {
const std::string kId = "0123456789abcdefABCDEF_-";
}

class TranscoderSessionTest : public ::testing::Test {
protected:
  void hear(const renderer_pb::Envelope &envelope) {
    session.onMessage(envelope.SerializeAsString());
  }

  renderer_pb::TranscodeOpenResult open(const std::string &id,
                                        const std::string &uri) {
    renderer_pb::Envelope envelope;
    envelope.set_message_id(77);
    auto &request = *envelope.mutable_transcode_open();
    request.set_transcode_id(id);
    request.mutable_source()->set_uri(uri);
    request.mutable_source()->set_mime_type("audio/flac");
    request.mutable_output()->set_media_type("audio/flac");
    hear(envelope);
    EXPECT_EQ(sent.back().in_reply_to(), 77u);
    return sent.back().transcode_open_result();
  }

  std::vector<renderer_pb::Envelope> sent;
  int gaveUp = 0;
  TranscodeStore store;
  TranscoderSession session{
      "core",
      {"id-1", "instance-1", "machine-1"},
      "Transcoder",
      9100,
      store,
      {.send =
           [this](const std::string &data) {
             EXPECT_TRUE(sent.emplace_back().ParseFromString(data));
           },
       .giveUp = [this] { ++gaveUp; }}};
};

TEST_F(TranscoderSessionTest, IntroducesItselfAsATranscoder) {
  session.onUp();

  ASSERT_EQ(sent.size(), 1u);
  const auto &hello = sent[0].hello();
  EXPECT_EQ(hello.kind(), renderer_pb::RENDERER_KIND_TRANSCODER);
  EXPECT_EQ(hello.renderer_id(), "id-1");
  EXPECT_EQ(hello.instance_id(), "instance-1");
  EXPECT_FALSE(hello.software_version().empty());
  EXPECT_EQ(hello.transcoder().stream_port(), 9100u);
  EXPECT_EQ(hello.transcoder().uri_schemes_size(), 4);
  EXPECT_EQ(hello.transcoder().output_media_types_size(), 2);
}

TEST_F(TranscoderSessionTest, OpensAndClosesWhatItIsTold) {
  const auto result = open(kId, "file:///a.flac");
  EXPECT_TRUE(result.accepted());
  EXPECT_EQ(result.stream_path(), "/stream/" + kId);
  const auto opened = store.find(kId);
  ASSERT_TRUE(opened);

  renderer_pb::Envelope close;
  close.mutable_transcode_close()->set_transcode_id(kId);
  hear(close);

  EXPECT_FALSE(store.find(kId));
  EXPECT_TRUE(opened->ended.stop_requested());
}

TEST_F(TranscoderSessionTest, RefusesOutLoud) {
  EXPECT_FALSE(open(kId, "ftp://host/a.flac").accepted());
  EXPECT_FALSE(open("short", "file:///a.flac").accepted());
  EXPECT_FALSE(open("0123456789abcdef/../x", "file:///a.flac").accepted());
  EXPECT_TRUE(open(kId, "file:///a.flac").accepted());
  const auto again = open(kId, "file:///b.flac");
  EXPECT_FALSE(again.accepted());
  EXPECT_FALSE(again.detail().empty());
  EXPECT_EQ(store.find(kId)->request.uri, "file:///a.flac");
}

TEST_F(TranscoderSessionTest, EverythingEndsWithTheLink) {
  open(kId, "file:///a.flac");
  const auto opened = store.find(kId);
  session.onDown();
  EXPECT_FALSE(store.find(kId));
  EXPECT_TRUE(opened->ended.stop_requested());
}

TEST_F(TranscoderSessionTest, GivesUpOnlyWhenTheCoreWillNeverHaveIt) {
  renderer_pb::Envelope goodbye;
  goodbye.mutable_goodbye()->set_reason(renderer_pb::Goodbye::REASON_SHUTDOWN);
  hear(goodbye);
  EXPECT_EQ(gaveUp, 0);
  goodbye.mutable_goodbye()->set_reason(renderer_pb::Goodbye::REASON_REPLACED);
  hear(goodbye);
  EXPECT_EQ(gaveUp, 1);
  goodbye.mutable_goodbye()->set_reason(renderer_pb::Goodbye::REASON_REJECTED);
  hear(goodbye);
  EXPECT_EQ(gaveUp, 2);
}

TEST_F(TranscoderSessionTest, SurvivesBytesThatAreNoMessage) {
  session.onMessage("\xff\xff\xff");
  EXPECT_TRUE(sent.empty());
}
