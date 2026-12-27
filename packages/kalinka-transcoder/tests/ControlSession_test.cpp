#include "ControlSession.h"

#include "LocalHttpServer.h"
#include "TestAudio.h"
#include "kalinka/transcoder/v1/transcoder.pb.h"

#include <condition_variable>
#include <deque>
#include <optional>

namespace transcoder_pb = kalinka::transcoder::v1;
using namespace std::chrono_literals;

namespace {
const std::string kId = "0123456789abcdefABCDEF_-";
}

class ControlSessionTest : public ::testing::Test {
protected:
  void open(const std::string &id, const std::string &uri, unsigned rate = 0) {
    transcoder_pb::Envelope envelope;
    auto &message = *envelope.mutable_open();
    message.set_stream_id(id);
    message.mutable_source()->set_uri(uri);
    message.mutable_source()->set_mime_type("audio/flac");
    message.mutable_output()->set_media_type("audio/flac");
    message.mutable_output()->set_sample_rate_hz(rate);
    session->onMessage(envelope.SerializeAsString());
  }

  void close(const std::string &id) {
    transcoder_pb::Envelope envelope;
    envelope.mutable_close()->set_stream_id(id);
    session->onMessage(envelope.SerializeAsString());
  }

  /// The next message sent but for Accepted; an empty one when none comes.
  transcoder_pb::Envelope heard(std::chrono::milliseconds within = 5s) {
    auto envelope = heardFirst(within);
    return envelope.has_accepted() ? heardFirst(within) : envelope;
  }

  transcoder_pb::Envelope heardFirst(std::chrono::milliseconds within = 5s) {
    std::unique_lock lock(mutex);
    if (!arrived.wait_for(lock, within, [this] { return !sent.empty(); }))
      return {};
    auto envelope = std::move(sent.front());
    sent.pop_front();
    return envelope;
  }

  transcoder_pb::Refused::Reason refusal() {
    return heard().refused().reason();
  }

  std::mutex mutex;
  std::condition_variable arrived;
  std::deque<transcoder_pb::Envelope> sent;
  TranscodeStore store{2};
  const ControlSession::Send keep = [this](const std::string &data) {
    std::lock_guard lock(mutex);
    EXPECT_TRUE(sent.emplace_back().ParseFromString(data));
    arrived.notify_all();
  };
  std::optional<ControlSession> session{std::in_place, store, keep};
  const std::string tone = "file://" + testFile("tone440.flac");
};

TEST_F(ControlSessionTest, SaysWhereToReadBeforeTheSourceIsOpen) {
  session->greet(8010);
  EXPECT_EQ(heardFirst().ready().audio_port(), 8010u);

  LocalHttpServer stalling(testFile("tone440.flac"));
  open(kId, stalling.url("/stall"));

  const auto accepted = heardFirst().accepted();
  EXPECT_EQ(accepted.stream_id(), kId);
  EXPECT_EQ(accepted.path(), "/stream/" + kId);
  EXPECT_TRUE(store.find(kId));
}

TEST_F(ControlSessionTest, SaysWhatItOpened) {
  open(kId, tone, 48000);

  const auto opened = heard().opened();
  EXPECT_EQ(opened.stream_id(), kId);
  EXPECT_EQ(opened.media_type(), "audio/flac");
  EXPECT_EQ(opened.source_format().sample_rate_hz(), 44100u);
  EXPECT_FALSE(opened.source_format().sample_format().empty());
  EXPECT_EQ(opened.output_format().sample_rate_hz(), 48000u);
  EXPECT_EQ(opened.output_format().channels(),
            opened.source_format().channels());
  EXPECT_GT(opened.duration_ms(), 0u);
  EXPECT_GT(opened.last_start_offset_ms(), 0u);
  EXPECT_GE(opened.seek_history_frames(), 8192u);
  bool resamples = false;
  for (const auto &step : opened.signal_path().steps())
    resamples |= step.kind() == "resample";
  EXPECT_TRUE(resamples);
}

TEST_F(ControlSessionTest, ClosingEndsTheStream) {
  open(kId, tone);
  heard();
  const auto transcode = store.find(kId);
  ASSERT_TRUE(transcode);

  close(kId);

  EXPECT_FALSE(store.find(kId));
  EXPECT_TRUE(transcode->ended().stop_requested());
}

TEST_F(ControlSessionTest, SaysWhyItOpensNothing) {
  using Refused = transcoder_pb::Refused;
  open(kId, "ftp://host/a.flac");
  EXPECT_EQ(refusal(), Refused::REASON_UNSUPPORTED);
  open("short", tone);
  EXPECT_EQ(refusal(), Refused::REASON_UNSUPPORTED);
  open("0123456789abcdef/../x", tone);
  EXPECT_EQ(refusal(), Refused::REASON_UNSUPPORTED);
  open(kId, "file:///nonexistent.flac");
  const auto unreadable = heard().refused();
  EXPECT_EQ(unreadable.stream_id(), kId);
  EXPECT_EQ(unreadable.reason(), Refused::REASON_UNREADABLE);
  EXPECT_FALSE(unreadable.detail().empty());
  EXPECT_FALSE(store.find(kId));

  open(kId, tone);
  EXPECT_TRUE(heard().has_opened());
  open(kId, tone);
  EXPECT_EQ(refusal(), Refused::REASON_UNSUPPORTED);
  open(kId + "2", tone);
  EXPECT_TRUE(heard().has_opened());
  open(kId + "3", tone);
  EXPECT_EQ(refusal(), Refused::REASON_BUSY);
}

TEST_F(ControlSessionTest, ClosingCallsOffWhatIsStillOpening) {
  LocalHttpServer stalling(testFile("tone440.flac"));
  open(kId, stalling.url("/stall"));
  while (!stalling.requestsTo("/stall"))
    std::this_thread::sleep_for(5ms);

  const auto began = std::chrono::steady_clock::now();
  close(kId);

  EXPECT_LT(std::chrono::steady_clock::now() - began, 3s);
  EXPECT_FALSE(store.find(kId));
  EXPECT_EQ(heard(50ms).payload_case(),
            transcoder_pb::Envelope::PAYLOAD_NOT_SET);
}

TEST_F(ControlSessionTest, EverythingItOpenedEndsWithIt) {
  open(kId, tone);
  heard();
  session.reset();
  EXPECT_FALSE(store.find(kId));
}

TEST_F(ControlSessionTest, LeavesAnotherSessionsStreamsAlone) {
  const auto other = "another-0123456789";
  ASSERT_TRUE(
      store.open(other, fileRequest(testFile("tone440.flac"), FormatFlac)));
  close(other);
  session.reset();
  EXPECT_TRUE(store.find(other));
}

TEST_F(ControlSessionTest, AnExpiredReaderCannotCloseANewOwnersStream) {
  session.emplace(store, keep, 100ms);
  open(kId, tone);
  ASSERT_TRUE(heard().has_opened());
  const auto old = store.find(kId);
  ASSERT_TRUE(heard().has_failed());
  const auto next =
      store.open(kId, fileRequest(testFile("tone440.flac"), FormatFlac));
  ASSERT_TRUE(next);
  close(kId);
  EXPECT_EQ(store.find(kId), *next);
  EXPECT_FALSE((*next)->ended().stop_requested());
}

TEST_F(ControlSessionTest, ClosesAStreamNobodyReads) {
  session.emplace(store, keep, 100ms);
  open(kId, tone);
  EXPECT_TRUE(heard().has_opened());
  open(kId + "2", tone);
  EXPECT_TRUE(heard().has_opened());

  EXPECT_TRUE(heard().has_failed());
  EXPECT_TRUE(heard().has_failed());
  EXPECT_FALSE(store.find(kId));
  open(kId, tone);
  EXPECT_TRUE(heard().has_opened());
}

TEST_F(ControlSessionTest, KeepsAStreamThatIsRead) {
  session.emplace(store, keep, 300ms);
  open(kId, tone);
  ASSERT_TRUE(heard().has_opened());
  const auto reading = store.find(kId)->run({});
  ASSERT_TRUE(reading);

  EXPECT_FALSE(heard(600ms).has_failed());
  EXPECT_TRUE(store.find(kId));
}

TEST_F(ControlSessionTest, ClosingDoesNotWaitForAReader) {
  open(kId, tone);
  ASSERT_TRUE(heard().has_opened());
  const auto began = std::chrono::steady_clock::now();
  close(kId);
  EXPECT_LT(std::chrono::steady_clock::now() - began, 3s);
  EXPECT_FALSE(heard(50ms).has_failed());
}

TEST_F(ControlSessionTest, ReportsAStreamThatBrokeOff) {
  open(kId, tone);
  heard();
  store.find(kId)->failed("The source failed");
  const auto failed = heard().failed();
  EXPECT_EQ(failed.stream_id(), kId);
  EXPECT_EQ(failed.detail(), "The source failed");
}

TEST_F(ControlSessionTest, SurvivesBytesThatAreNoMessage) {
  session->onMessage("\xff\xff\xff");
  EXPECT_EQ(heard(50ms).payload_case(),
            transcoder_pb::Envelope::PAYLOAD_NOT_SET);
}

TEST_F(ControlSessionTest, FullServiceDoesNotBlockFollowingCloseAndOpen) {
  for (const auto &id : {kId, kId + "2"}) {
    open(id, tone);
    ASSERT_TRUE(heard().has_opened());
  }
  transcoder_pb::Envelope envelope;
  auto &message = *envelope.mutable_open();
  message.set_stream_id(kId + "3");
  message.mutable_source()->set_uri(tone);
  message.mutable_source()->set_mime_type("audio/flac");
  message.mutable_output()->set_media_type("audio/flac");
  message.mutable_playback()->set_session(1);
  message.mutable_playback()->set_generation(1);
  message.mutable_playback()->set_occurrence(1);
  const auto began = std::chrono::steady_clock::now();
  session->onMessage(envelope.SerializeAsString());
  close(kId);
  EXPECT_LT(std::chrono::steady_clock::now() - began, 150ms);
  EXPECT_EQ(refusal(), transcoder_pb::Refused::REASON_BUSY);
  message.mutable_playback()->set_generation(2);
  session->onMessage(envelope.SerializeAsString());
  EXPECT_TRUE(heardFirst().has_accepted());
}
