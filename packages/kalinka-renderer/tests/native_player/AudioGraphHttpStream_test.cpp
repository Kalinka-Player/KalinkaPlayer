#include "AudioGraphHttpStream.h"

#include <curl/curl.h>
#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <algorithm>
#include <fstream>
#include <iterator>
#include <memory>
#include <vector>

#include "CapturedLog.h"
#include "LocalHttpServer.h"
#include "ScopedEnvironmentVariable.h"
#include "TestHelpers.h"

namespace {
std::vector<uint8_t> readToEnd(AudioGraphHttpStream &stream) {
  std::vector<uint8_t> content;
  size_t available = 0;
  while ((available = stream.waitForData(std::stop_token(), 1)) != 0) {
    const size_t start = content.size();
    content.resize(start + available);
    content.resize(start + stream.read(content.data() + start, available));
  }
  return content;
}

std::vector<uint8_t> fileContent(const std::string &path) {
  std::ifstream file(path, std::ios::binary);
  return {std::istreambuf_iterator<char>(file),
          std::istreambuf_iterator<char>()};
}
} // namespace

class AudioGraphHttpStreamTest : public ::testing::Test {
protected:
  // Several buffers long, so seeking past what is buffered asks for a range.
  const std::string file = testFile("tone880.flac");
  LocalHttpServer server{file};
  const std::string url = server.url("/ranged");
  const std::string urlNoRanges = server.url("/whole");
  const size_t bufferSize = 32768;
  const std::chrono::seconds stallTimeout{1};

  void SetUp() override {}

  bool waitForRequest(const std::string &path) {
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(3);
    while (server.requestsTo(path) == 0 &&
           std::chrono::steady_clock::now() < deadline) {
      std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    return server.requestsTo(path) == 1;
  }
};

TEST(AudioGraphHttpLoopbackTest, ReadsLocalFragmentsWithoutTheSystemProxy) {
  const ScopedEnvironmentVariable proxy("http_proxy", "http://127.0.0.1:1");
  const ScopedEnvironmentVariable lower("no_proxy", "");
  const ScopedEnvironmentVariable upper("NO_PROXY", "");
  const auto file = testFile("tone880.flac");
  LocalHttpServer server(file);
  AudioGraphHttpStream stream(1, server.url("/ranged"), 32768, 65536);
  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_GT(server.requestsTo("/ranged"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, constructor_destructor) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
}

TEST_F(AudioGraphHttpStreamTest,
       RadioDiscardsFictitiousRangesBeforeDeliveringAudio) {
  AudioGraphHttpStream stream(1, server.url("/radio"), bufferSize, 384000);
  ASSERT_GT(stream.waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
  ASSERT_TRUE(stream.getState().streamInfo);
  EXPECT_EQ(stream.getState().streamInfo->streamSize, 0u);
  EXPECT_EQ(stream.getState().streamInfo->prebufferMs, 1000u);
  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(server.requestsTo("/radio"), 2u);
}

TEST_F(AudioGraphHttpStreamTest,
       ExplicitLiveCaptureDoesNotRequestABroadcastReserve) {
  AudioGraphHttpStream stream(1, server.url("/live-held"), bufferSize);
  ASSERT_GT(stream.waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
  ASSERT_TRUE(stream.getState().streamInfo);
  EXPECT_EQ(stream.getState().streamInfo->streamSize, 0u);
  EXPECT_EQ(stream.getState().streamInfo->prebufferMs, 0u);
}

TEST_F(AudioGraphHttpStreamTest, PausedMusicSurvivesTheBroadcastTimeout) {
  AudioGraphHttpStream stream(1, server.url("/music-held"), bufferSize, 0,
                              stallTimeout);
  ASSERT_GT(stream.waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
  const auto info = stream.getState().streamInfo;
  ASSERT_TRUE(info && info->music);
  EXPECT_EQ(info->prebufferMs, 40u);
  std::this_thread::sleep_for(stallTimeout * 2);
  server.release();
  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo("/music-held"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, ReportsStartupTimeWithoutTheAddress) {
  CapturedLog log;
  {
    AudioGraphHttpStream stream(1, url, bufferSize);
    EXPECT_EQ(readToEnd(stream), fileContent(file));
  }
  const auto lines = log.str();
  EXPECT_THAT(lines, testing::HasSubstr("Audio HTTP response in "));
  EXPECT_THAT(lines, testing::Not(testing::HasSubstr(url)));
}

TEST_F(AudioGraphHttpStreamTest, RadioCannotLoopOnARefusedContinuousRequest) {
  AudioGraphHttpStream stream(1, server.url("/radio-always-ranged"),
                              bufferSize);
  EXPECT_TRUE(readToEnd(stream).empty());
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::ERROR);
  EXPECT_EQ(server.requestsTo("/radio-always-ranged"), 2u);
}

TEST_F(AudioGraphHttpStreamTest, ShoutcastStatusAndHeadersAreNotAudio) {
  AudioGraphHttpStream stream(1, server.url("/shoutcast"), bufferSize);
  ASSERT_GT(stream.waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
  ASSERT_TRUE(stream.getState().streamInfo);
  EXPECT_EQ(stream.getState().streamInfo->streamSize, 0u);
  EXPECT_EQ(stream.getState().streamInfo->prebufferMs, 1000u);
  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo("/shoutcast"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, IdentifiesItselfOnRangeRequestsAndRedirects) {
  for (const auto *path : {"/requires-user-agent",
                            "/redirect/302//requires-user-agent"}) {
    SCOPED_TRACE(path);
    const auto requestsBefore = server.requestsTo("/requires-user-agent");
    AudioGraphHttpStream stream(1, server.url(path), bufferSize, 8192);
    EXPECT_EQ(readToEnd(stream), fileContent(file));
    EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
    // Every range resets the request; its identity must survive that too.
    EXPECT_GT(server.requestsTo("/requires-user-agent"), requestsBefore + 1);
  }
}

TEST_F(AudioGraphHttpStreamTest, read) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.streamInfo.value().streamType, StreamType::BYTES);
  size_t totalLength = state.streamInfo.value().streamSize;
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }
  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(totalBytesRead, totalLength);
}

TEST_F(AudioGraphHttpStreamTest, read_no_ranges) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, urlNoRanges, bufferSize);
  auto audioGraphHttpStreamChunked = std::make_shared<AudioGraphHttpStream>(1, 
      urlNoRanges, bufferSize, bufferSize / 2);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  size_t totalLength = state.streamInfo.value().streamSize;
  EXPECT_EQ(totalLength, fileContent(file).size());
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }
  size_t totalBytesReadChunked = 0;
  while ((bytesToRead = audioGraphHttpStreamChunked->waitForData(
              std::stop_token(), 1)) != 0) {
    audioGraphHttpStreamChunked->read(data.data(), bytesToRead);
    totalBytesReadChunked += bytesToRead;
  }
  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(audioGraphHttpStreamChunked->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_GT(totalBytesRead, 0);
  EXPECT_EQ(totalBytesRead, totalBytesReadChunked);
}

TEST_F(AudioGraphHttpStreamTest, test_broken_url_set_error_status) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(1, 
      server.url("/missing"), bufferSize);
  std::vector<uint8_t> data(bufferSize);
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }
  EXPECT_EQ(audioGraphHttpStream->getState().state, AudioGraphNodeState::ERROR);
  EXPECT_EQ(totalBytesRead, 0);
}

TEST_F(AudioGraphHttpStreamTest, redirect_without_location_is_an_error_not_a_retry) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/redirect-without-location"), bufferSize);

  auto state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::ERROR,
                             std::chrono::seconds(5));

  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error.has_value());
  EXPECT_THAT(state.error->message, ::testing::HasSubstr("code 302"));
  EXPECT_EQ(server.requestsTo("/redirect-without-location"), 1u);
}

class AudioGraphHttpRedirectTest : public AudioGraphHttpStreamTest,
                                   public ::testing::WithParamInterface<int> {};

TEST_P(AudioGraphHttpRedirectTest, follows_relative_redirect_for_each_range) {
  const std::string path = "/redirect/" + std::to_string(GetParam()) + "//ranged";
  const auto expected = fileContent(file);
  const size_t chunkSize = bufferSize / 2;
  AudioGraphHttpStream stream(1, server.url(path), bufferSize, chunkSize);

  EXPECT_EQ(readToEnd(stream), expected);
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  const size_t chunks = (expected.size() + chunkSize - 1) / chunkSize;
  EXPECT_GT(chunks, 1u);
  EXPECT_EQ(server.requestsTo(path), chunks);
  EXPECT_EQ(server.requestsTo("/ranged"), chunks);
}

INSTANTIATE_TEST_SUITE_P(HttpStatus, AudioGraphHttpRedirectTest,
                         ::testing::Values(301, 302, 303, 307, 308));

TEST_F(AudioGraphHttpStreamTest, follows_absolute_redirect_to_another_server) {
  LocalHttpServer destination(file);
  const auto path = "/redirect/302/" + destination.url("/moved");
  AudioGraphHttpStream stream(1, server.url(path), bufferSize);

  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo(path), 1u);
  EXPECT_EQ(destination.requestsTo("/moved"), 1u);
  EXPECT_EQ(destination.requestsTo("/ranged"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, seeks_through_original_redirect_url) {
  const auto expected = fileContent(file);
  AudioGraphHttpStream stream(1, server.url("/moved"), bufferSize);
  ASSERT_EQ(readToEnd(stream), expected);
  const size_t position = expected.size() / 2;

  ASSERT_EQ(stream.seekTo(position), position);

  EXPECT_EQ(readToEnd(stream),
            std::vector<uint8_t>(expected.begin() + position, expected.end()));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo("/moved"), 2u);
  EXPECT_EQ(server.requestsTo("/ranged"), 2u);
}

TEST_F(AudioGraphHttpStreamTest,
       resumes_stalled_transfer_through_original_redirect_url) {
  const std::string path = "/redirect/302//stall-once";
  AudioGraphHttpStream stream(1, server.url(path), bufferSize, 0, stallTimeout);

  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo(path), 2u);
  EXPECT_EQ(server.requestsTo("/stall-once"), 2u);
}

TEST_F(AudioGraphHttpStreamTest, redirect_headers_do_not_describe_the_audio) {
  AudioGraphHttpStream stream(1, server.url("/redirect-headers"), bufferSize);
  const auto state = waitForStatus(stream, AudioGraphNodeState::STREAMING,
                                   std::chrono::seconds(5));
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->streamSize, fileContent(file).size());
  EXPECT_EQ(readToEnd(stream), fileContent(file));
}

TEST_F(AudioGraphHttpStreamTest, redirect_loop_stops_at_limit_without_retrying) {
  AudioGraphHttpStream stream(1, server.url("/redirect-loop"), bufferSize);
  const auto state = waitForStatus(stream, AudioGraphNodeState::ERROR,
                                   std::chrono::seconds(5));
  ASSERT_TRUE(state.error);
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(curl_easy_strerror(CURLE_TOO_MANY_REDIRECTS)));
  EXPECT_EQ(server.requestsTo("/redirect-loop"), 4u);
  EXPECT_TRUE(readToEnd(stream).empty());
}

class AudioGraphHttpRedirectLimitTest
    : public AudioGraphHttpStreamTest,
      public ::testing::WithParamInterface<long> {};

TEST_P(AudioGraphHttpRedirectLimitTest, enforces_configured_limit_without_retrying) {
  AudioGraphHttpStream stream(1, server.url("/redirect-loop"), bufferSize, 0,
                              AudioGraphHttpStream::DEFAULT_STALL_TIMEOUT,
                              GetParam());
  const auto state = waitForStatus(stream, AudioGraphNodeState::ERROR,
                                   std::chrono::seconds(5));
  ASSERT_TRUE(state.error);
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(curl_easy_strerror(CURLE_TOO_MANY_REDIRECTS)));
  EXPECT_EQ(server.requestsTo("/redirect-loop"), std::max(GetParam(), 0L) + 1);
  EXPECT_TRUE(readToEnd(stream).empty());
}

INSTANTIATE_TEST_SUITE_P(RedirectLimit, AudioGraphHttpRedirectLimitTest,
                         ::testing::Values(-1L, 0L, 1L, 5L));

TEST_F(AudioGraphHttpStreamTest, redirect_rejects_ftp_without_retrying) {
  const std::string path = "/redirect/302/ftp://127.0.0.1/audio.flac";
  AudioGraphHttpStream stream(1, server.url(path), bufferSize);
  const auto state = waitForStatus(stream, AudioGraphNodeState::ERROR,
                                   std::chrono::seconds(5));
  ASSERT_TRUE(state.error);
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(curl_easy_strerror(CURLE_UNSUPPORTED_PROTOCOL)));
  EXPECT_EQ(server.requestsTo(path), 1u);
  EXPECT_TRUE(readToEnd(stream).empty());
}

TEST_F(AudioGraphHttpStreamTest,
       redirect_errors_do_not_expose_url_in_logs_or_state) {
  const std::string secret = "private-redirect-token";
  const auto path = "/redirect/302/" + secret + "://example.com/audio.flac";
  CapturedLog log;
  StreamState state(AudioGraphNodeState::PREPARING);
  {
    AudioGraphHttpStream stream(1, server.url(path), bufferSize);
    state = waitForStatus(stream, AudioGraphNodeState::ERROR,
                          std::chrono::seconds(5));
  }

  ASSERT_TRUE(state.error);
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(curl_easy_strerror(CURLE_UNSUPPORTED_PROTOCOL)));
  EXPECT_THAT(state.error->message, ::testing::Not(::testing::HasSubstr(secret)));
  EXPECT_THAT(log.str(), ::testing::HasSubstr("Libcurl exception"));
  EXPECT_THAT(log.str(), ::testing::Not(::testing::HasSubstr(secret)));
}

TEST_F(AudioGraphHttpStreamTest, seekTo_forward) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  auto contentLength = state.streamInfo.value().streamSize;
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  size_t halfContent = contentLength / 2;
  EXPECT_GT(contentLength, 0);
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    size_t sizeToRead = std::min(halfContent - totalBytesRead, bytesToRead);
    audioGraphHttpStream->read(data.data(), sizeToRead);
    totalBytesRead += sizeToRead;

    if (totalBytesRead == halfContent) {
      break;
    };
  }
  // Wait for the buffers to be full
  std::this_thread::sleep_for(std::chrono::milliseconds(2000));
  audioGraphHttpStream->seekTo(halfContent + halfContent / 2);

  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(totalBytesRead, contentLength - halfContent / 2);
}

TEST_F(AudioGraphHttpStreamTest, seekTo_backward) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  auto contentLength = state.streamInfo.value().streamSize;
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  size_t halfContent = contentLength / 2;
  EXPECT_GT(contentLength, 0);
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    size_t sizeToRead = std::min(halfContent - totalBytesRead, bytesToRead);
    audioGraphHttpStream->read(data.data(), sizeToRead);
    totalBytesRead += sizeToRead;

    if (totalBytesRead == halfContent) {
      break;
    };
  }

  // Wait for the buffers to be full
  std::this_thread::sleep_for(std::chrono::milliseconds(2000));
  audioGraphHttpStream->seekTo(halfContent / 2);

  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(totalBytesRead, halfContent + (contentLength - halfContent / 2));
}

TEST_F(AudioGraphHttpStreamTest, seekTo_backward_after_finished) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  auto contentLength = state.streamInfo.value().streamSize;
  size_t bytesToRead = 0;
  size_t totalBytesRead = 0;
  size_t halfContent = contentLength - bufferSize / 2;
  EXPECT_GT(contentLength, 0);
  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    size_t sizeToRead = std::min(halfContent - totalBytesRead, bytesToRead);
    audioGraphHttpStream->read(data.data(), sizeToRead);
    totalBytesRead += sizeToRead;

    if (totalBytesRead == halfContent) {
      break;
    };
  }

  audioGraphHttpStream->seekTo(0);

  totalBytesRead = 0;

  while ((bytesToRead =
              audioGraphHttpStream->waitForData(std::stop_token(), 1)) != 0) {
    audioGraphHttpStream->read(data.data(), bytesToRead);
    totalBytesRead += bytesToRead;
  }

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(totalBytesRead, contentLength);
}

// The end and the state are set on different threads; a reader sees both.
TEST_F(AudioGraphHttpStreamTest, AReaderThatFindsTheEndFindsTheStreamFinished) {
  for (int attempt = 0; attempt < 200; ++attempt) {
    AudioGraphHttpStream stream(1, urlNoRanges, bufferSize);
    readToEnd(stream);
    ASSERT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED)
        << "attempt " << attempt;
  }
}

TEST_F(AudioGraphHttpStreamTest, seekToEnd) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  auto contentLength = state.streamInfo.value().streamSize;

  audioGraphHttpStream->seekTo(contentLength);
  state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::FINISHED,
                        std::chrono::milliseconds(1000));
  EXPECT_EQ(state.state, AudioGraphNodeState::FINISHED);
}

TEST_F(AudioGraphHttpStreamTest, seekToEndAndBack) {
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize);
  std::vector<uint8_t> data(bufferSize);
  auto state =
      waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  auto contentLength = state.streamInfo.value().streamSize;

  audioGraphHttpStream->seekTo(contentLength);
  state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::FINISHED,
                        std::chrono::milliseconds(1000));
  EXPECT_EQ(state.state, AudioGraphNodeState::FINISHED);

  audioGraphHttpStream->seekTo(0);
  state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
}

TEST_F(AudioGraphHttpStreamTest, read_whole_dump) {
  auto audioGraphHttpStreamChunked =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize, bufferSize / 2);
  auto audioGraphHttpStream =
      std::make_shared<AudioGraphHttpStream>(1, url, bufferSize, 0);
  std::vector<uint8_t> data(bufferSize);

  size_t bytesRead = 0;

  while (audioGraphHttpStream->waitForData(std::stop_token(), 1) != 0) {
    bytesRead += audioGraphHttpStream->read(data.data(), bufferSize);
  }
  size_t bytesReadChunked = 0;
  while (audioGraphHttpStreamChunked->waitForData(std::stop_token(), 1) != 0) {
    bytesReadChunked +=
        audioGraphHttpStreamChunked->read(data.data(), bufferSize);
  }

  EXPECT_EQ(bytesRead, bytesReadChunked);
}

TEST_F(AudioGraphHttpStreamTest, final_chunk_reads_through_eof_on_strict_server) {
  const auto expected = fileContent(file);
  const size_t chunkSize = bufferSize / 2;
  ASSERT_GT(expected.size(), chunkSize);
  ASSERT_NE(expected.size() % chunkSize, 0);
  AudioGraphHttpStream stream(1, server.url("/strict-ranged"), bufferSize,
                              chunkSize);

  const auto content = readToEnd(stream);

  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  ASSERT_EQ(content.size(), expected.size());
  EXPECT_TRUE(std::equal(content.begin(), content.end(), expected.begin()));
  EXPECT_EQ(server.requestsTo("/strict-ranged"),
            (expected.size() + chunkSize - 1) / chunkSize);
}

TEST_F(AudioGraphHttpStreamTest, seek_near_eof_reads_remaining_bytes_on_strict_server) {
  const auto expected = fileContent(file);
  const size_t chunkSize = bufferSize / 2;
  const size_t tailSize = 1000;
  ASSERT_GT(expected.size(), bufferSize + chunkSize + tailSize);
  AudioGraphHttpStream stream(1, server.url("/strict-ranged"), bufferSize,
                              chunkSize);
  ASSERT_EQ(waitForStatus(stream, AudioGraphNodeState::STREAMING,
                          std::chrono::seconds(5)).state,
            AudioGraphNodeState::STREAMING);
  const size_t position = expected.size() - tailSize;

  ASSERT_EQ(stream.seekTo(position), position);
  const auto content = readToEnd(stream);

  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  ASSERT_EQ(content.size(), tailSize);
  EXPECT_TRUE(std::equal(content.begin(), content.end(),
                         expected.begin() + position));
}

TEST_F(AudioGraphHttpStreamTest, server_that_refuses_every_range_is_read_without_one) {
  CapturedLog log;
  StreamState streaming(AudioGraphNodeState::PREPARING);
  std::vector<uint8_t> content;
  StreamState finished(AudioGraphNodeState::PREPARING);
  {
    AudioGraphHttpStream stream(1, server.url("/refuses-ranges"), bufferSize,
                                bufferSize / 2);
    streaming = waitForStatus(stream, AudioGraphNodeState::STREAMING,
                              std::chrono::seconds(5));
    content = readToEnd(stream);
    finished = stream.getState();
  }

  ASSERT_TRUE(streaming.streamInfo.has_value());
  EXPECT_EQ(streaming.streamInfo->streamSize, 0u);
  EXPECT_EQ(finished.state, AudioGraphNodeState::FINISHED);
  EXPECT_TRUE(content == fileContent(file));
  EXPECT_EQ(server.requestsTo("/refuses-ranges"), 2u);
  EXPECT_THAT(log.str(), ::testing::HasSubstr("refused the first byte range"));
  EXPECT_THAT(log.str(), ::testing::Not(::testing::HasSubstr("not satisfiable")));
  EXPECT_THAT(log.str(), ::testing::Not(::testing::HasSubstr("[error]")));
  EXPECT_THAT(log.str(), ::testing::Not(::testing::HasSubstr("[critical]")));
}

TEST_F(AudioGraphHttpStreamTest, server_that_refuses_every_range_refuses_a_seek) {
  const auto expected = fileContent(file);
  AudioGraphHttpStream stream(1, server.url("/refuses-ranges"), bufferSize,
                              bufferSize / 2);
  ASSERT_TRUE(readToEnd(stream) == expected);

  EXPECT_EQ(stream.seekTo(expected.size() / 2), expected.size());

  EXPECT_TRUE(readToEnd(stream).empty());
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  std::this_thread::sleep_for(std::chrono::milliseconds(200));
  EXPECT_EQ(server.requestsTo("/refuses-ranges"), 2u);
}

TEST_F(AudioGraphHttpStreamTest, BufferedBytesDoNotMakeARefusedSeekSucceed) {
  constexpr auto held = LocalHttpServer::HELD_BYTES;
  AudioGraphHttpStream stream(1, server.url("/held"), 2 * held);
  ASSERT_EQ(stream.waitForDataFor({}, std::chrono::seconds(2), held), held);
  EXPECT_NE(stream.seekTo(held), held);
  server.release();
  EXPECT_EQ(readToEnd(stream), fileContent(file));
  EXPECT_EQ(server.requestsTo("/held"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, seek_refused_mid_stream_leaves_the_transfer_running) {
  // A live stream refuses ranges in its header, the other with a 416 first.
  for (const auto &[path, requests] :
       {std::pair{"/live-held", 1u}, std::pair{"/refuses-ranges-held", 2u}}) {
    SCOPED_TRACE(path);
    LocalHttpServer held(file);
    AudioGraphHttpStream stream(1, held.url(path), bufferSize);
    std::vector<uint8_t> content(1000);
    ASSERT_EQ(stream.waitForData({}, content.size()), content.size());
    ASSERT_EQ(stream.read(content.data(), content.size()), content.size());

    EXPECT_EQ(stream.seekTo(content.size() / 2), content.size());

    held.release();
    const auto rest = readToEnd(stream);
    content.insert(content.end(), rest.begin(), rest.end());
    EXPECT_TRUE(content == fileContent(file));
    EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
    EXPECT_EQ(held.requestsTo(path), requests);
  }
}

TEST_F(AudioGraphHttpStreamTest, range_refused_once_data_has_arrived_is_an_error) {
  AudioGraphHttpStream stream(1, server.url("/ranged-once"), bufferSize,
                              bufferSize / 2);

  const auto state = waitForStatus(stream, AudioGraphNodeState::ERROR,
                                   std::chrono::seconds(5));

  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error.has_value());
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr("Request range not satisfiable"));
  EXPECT_EQ(server.requestsTo("/ranged-once"), 2u);
}

TEST_F(AudioGraphHttpStreamTest, range_refused_on_a_resume_is_an_error) {
  // Only the resume's offset sets this 416 apart from a refusal of every range.
  AudioGraphHttpStream stream(1, server.url("/refuses-a-resume"), bufferSize, 0,
                              stallTimeout);

  const auto content = readToEnd(stream);

  const auto state = stream.getState();
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error.has_value());
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(
                  "Request range not satisfiable, " +
                  std::to_string(LocalHttpServer::STALL_OFTEN_BYTES) + "/"));
  EXPECT_EQ(content.size(), LocalHttpServer::STALL_OFTEN_BYTES);
  EXPECT_EQ(server.requestsTo("/refuses-a-resume"), 2u);
}

TEST_F(AudioGraphHttpStreamTest, strict_server_refusing_the_first_range_still_seeks) {
  const auto expected = fileContent(file);
  // Reaching past the end of the file is what a strict server refuses.
  AudioGraphHttpStream stream(1, server.url("/strict-ranged"), bufferSize,
                              expected.size() * 2);
  ASSERT_TRUE(readToEnd(stream) == expected);
  const size_t position = expected.size() / 2;

  ASSERT_EQ(stream.seekTo(position), position);

  EXPECT_TRUE(readToEnd(stream) ==
              std::vector<uint8_t>(expected.begin() + position, expected.end()));
  EXPECT_EQ(stream.getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo("/strict-ranged"), 3u);
}

TEST_F(AudioGraphHttpStreamTest, stalled_transfer_ends_in_timeout_error) {
  // Every attempt stalls: the first request and the three retries.
  const size_t attempts = 4;
  const auto started = std::chrono::steady_clock::now();
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/stall"), bufferSize, 0, stallTimeout);

  auto state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::ERROR,
                             std::chrono::seconds(20));

  // libcurl looks in on a quiet transfer about once a second; plus reconnects.
  EXPECT_LT(std::chrono::steady_clock::now() - started,
            attempts * (stallTimeout + std::chrono::seconds(1)) +
                std::chrono::seconds(1));
  EXPECT_EQ(server.requestsTo("/stall"), attempts);
  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error.has_value());
  EXPECT_EQ(state.error->source, StreamErrorSource::HTTP_STREAM);
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr(curl_easy_strerror(CURLE_OPERATION_TIMEDOUT)));
  EXPECT_THAT(state.error->message,
              ::testing::HasSubstr("Nothing received for 1 s"));
}

TEST_F(AudioGraphHttpStreamTest, stalled_transfer_resumes_where_it_stopped) {
  const auto started = std::chrono::steady_clock::now();
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/stall-once"), bufferSize, 0, stallTimeout);

  const auto content = readToEnd(*audioGraphHttpStream);

  // Otherwise the first request never stalled and nothing was resumed.
  EXPECT_GE(std::chrono::steady_clock::now() - started, stallTimeout);
  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  const auto expected = fileContent(file);
  ASSERT_EQ(content.size(), expected.size());
  const auto differs =
      std::mismatch(content.begin(), content.end(), expected.begin()).first;
  EXPECT_TRUE(differs == content.end())
      << "first difference at byte " << differs - content.begin();
}

TEST_F(AudioGraphHttpStreamTest, resume_answered_with_the_whole_file_skips_what_was_read) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/forgets-ranges"), bufferSize, 0, stallTimeout);

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  const auto expected = fileContent(file);
  ASSERT_EQ(content.size(), expected.size());
  EXPECT_TRUE(std::equal(content.begin(), content.end(), expected.begin()));
}

TEST_F(AudioGraphHttpStreamTest, stall_before_headers_still_reads_every_chunk) {
  // Chunked, so a length never learned would end the stream after one chunk.
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/silent-once"), bufferSize, bufferSize / 2, stallTimeout);

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(content.size(), fileContent(file).size());
}

TEST_F(AudioGraphHttpStreamTest, server_error_before_the_length_still_reads_every_chunk) {
  // Chunked, so a length never learned would end the stream after one chunk.
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/fail-once"), bufferSize, bufferSize / 2);

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(content.size(), fileContent(file).size());
}

TEST_F(AudioGraphHttpStreamTest, slow_error_page_is_not_a_stall) {
  ASSERT_GT(LocalHttpServer::TRICKLE_TIME, stallTimeout);
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/slow-missing"), bufferSize, 0, stallTimeout);

  auto state = waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::ERROR,
                             std::chrono::seconds(10));

  ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(state.error.has_value());
  EXPECT_THAT(state.error->message, ::testing::HasSubstr("code 404"));
}

TEST_F(AudioGraphHttpStreamTest, negative_stall_timeout_never_gives_up) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, url, bufferSize, 0, std::chrono::seconds(-1));

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(content.size(), fileContent(file).size());
}

TEST_F(AudioGraphHttpStreamTest, full_buffer_is_not_a_stall) {
  // The blocked write holds the newest bytes, so nothing renews the clock.
  ASSERT_GT(LocalHttpServer::HELD_BYTES, bufferSize);
  ASSERT_LE(LocalHttpServer::HELD_BYTES - bufferSize,
            static_cast<size_t>(CURL_MAX_WRITE_SIZE));
  // Without ranges there is no retry to hide a stall wrongly seen.
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/held"), bufferSize, 0, stallTimeout);

  // A paused player: the whole file is one request, held up on a full buffer.
  audioGraphHttpStream->waitForData(std::stop_token(), bufferSize);
  std::this_thread::sleep_for(stallTimeout * 2);
  std::vector<uint8_t> content(bufferSize);
  content.resize(audioGraphHttpStream->read(content.data(), content.size()));
  // Time for that check to run, well inside the stall timeout.
  std::this_thread::sleep_for(std::chrono::milliseconds(250));
  server.release();
  const auto rest = readToEnd(*audioGraphHttpStream);
  content.insert(content.end(), rest.begin(), rest.end());

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(content.size(), fileContent(file).size());
}

TEST_F(AudioGraphHttpStreamTest, sender_quiet_for_less_than_the_timeout_is_not_a_stall) {
  // Half of it spans one of libcurl's once-a-second looks at a quiet transfer.
  const std::chrono::seconds patientTimeout{3};
  // Without ranges there is no retry to hide a stall wrongly seen.
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/held"), bufferSize, 0, patientTimeout);
  std::jthread resume([this, patientTimeout] {
    std::this_thread::sleep_for(std::chrono::milliseconds(patientTimeout) / 2);
    server.release();
  });

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  EXPECT_EQ(server.requestsTo("/held"), 1u);
  EXPECT_TRUE(content == fileContent(file));
}

TEST_F(AudioGraphHttpStreamTest, stopping_a_stalled_stream_is_prompt) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/stall"), bufferSize);
  waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  // Let the callback return so cancellation has to wake a quiet socket.
  std::this_thread::sleep_for(std::chrono::milliseconds(100));

  const auto stopping = std::chrono::steady_clock::now();
  audioGraphHttpStream.reset();

  EXPECT_LT(std::chrono::steady_clock::now() - stopping,
            std::chrono::milliseconds(250));
}

TEST_F(AudioGraphHttpStreamTest, seeking_a_stalled_stream_is_prompt) {
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/stall-once"), bufferSize);
  waitForStatus(*audioGraphHttpStream, AudioGraphNodeState::STREAMING);
  std::this_thread::sleep_for(std::chrono::milliseconds(100));
  const auto expected = fileContent(file);
  const size_t position = expected.size() / 2;

  const auto seeking = std::chrono::steady_clock::now();
  EXPECT_EQ(audioGraphHttpStream->seekTo(position), position);
  EXPECT_LT(std::chrono::steady_clock::now() - seeking,
            std::chrono::milliseconds(250));

  const auto content = readToEnd(*audioGraphHttpStream);
  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  ASSERT_EQ(content.size(), expected.size() - position);
  EXPECT_TRUE(std::equal(content.begin(), content.end(),
                         expected.begin() + position));
}

TEST_F(AudioGraphHttpStreamTest, stop_wakes_request_before_headers) {
  auto stream = std::make_unique<AudioGraphHttpStream>(
      1, server.url("/silent-once"), bufferSize);
  ASSERT_TRUE(waitForRequest("/silent-once"));
  std::this_thread::sleep_for(std::chrono::milliseconds(100));
  const auto stopping = std::chrono::steady_clock::now();
  stream.reset();
  EXPECT_LT(std::chrono::steady_clock::now() - stopping,
            std::chrono::milliseconds(250));
}

TEST_F(AudioGraphHttpStreamTest, stop_wakes_http_retry_backoff) {
  auto stream = std::make_unique<AudioGraphHttpStream>(
      1, server.url("/fail-once"), bufferSize);
  ASSERT_TRUE(waitForRequest("/fail-once"));
  std::this_thread::sleep_for(std::chrono::milliseconds(100));
  const auto stopping = std::chrono::steady_clock::now();
  stream.reset();
  EXPECT_LT(std::chrono::steady_clock::now() - stopping,
            std::chrono::milliseconds(250));
  EXPECT_EQ(server.requestsTo("/fail-once"), 1u);
}

TEST_F(AudioGraphHttpStreamTest, stalls_between_progress_do_not_use_up_retries) {
  const auto expected = fileContent(file);
  // More stalls than the first request and its three retries.
  ASSERT_GT(expected.size() / LocalHttpServer::STALL_OFTEN_BYTES, 4u);
  auto audioGraphHttpStream = std::make_shared<AudioGraphHttpStream>(
      1, server.url("/stall-often"), bufferSize, 0, stallTimeout);

  const auto content = readToEnd(*audioGraphHttpStream);

  EXPECT_EQ(audioGraphHttpStream->getState().state,
            AudioGraphNodeState::FINISHED);
  ASSERT_EQ(content.size(), expected.size());
  EXPECT_TRUE(std::equal(content.begin(), content.end(), expected.begin()));
}

TEST_F(AudioGraphHttpStreamTest, LiveChunkedResponseHasUnknownLength) {
  AudioGraphHttpStream stream(1, server.url("/live"), bufferSize);
  const auto state = waitForStatus(stream, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->streamSize, 0);
  EXPECT_EQ(readToEnd(stream), fileContent(file));
}

TEST_F(AudioGraphHttpStreamTest, LivePauseDoesNotBecomeStallOrEof) {
  AudioGraphHttpStream stream(1, server.url("/live-held"), bufferSize, 0,
                              std::chrono::seconds(1));
  const auto state = waitForStatus(stream, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->streamSize, 0);
  std::vector<uint8_t> first(1000);
  ASSERT_EQ(stream.waitForData({}, 1000), 1000);
  ASSERT_EQ(stream.read(first.data(), first.size()), 1000);
  EXPECT_EQ(stream.waitForDataFor({}, std::chrono::milliseconds(2200), 1), 0);
  EXPECT_NE(stream.getState().state, AudioGraphNodeState::ERROR);
  EXPECT_NE(stream.getState().state, AudioGraphNodeState::FINISHED);
  server.release();
  const auto rest = readToEnd(stream);
  first.insert(first.end(), rest.begin(), rest.end());
  EXPECT_EQ(first, fileContent(file));
  EXPECT_EQ(server.requestsTo("/live-held"), 1);
}
