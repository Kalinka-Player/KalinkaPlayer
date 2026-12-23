#include "StreamServer.h"

#include "AudioGraphHttpStream.h"
#include "LocalHttpServer.h"
#include "TestAudio.h"

#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>

#include <future>
#include <thread>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;
using namespace std::chrono_literals;

namespace {
const std::string kId = "0123456789abcdefABCDEF_-";
}

class StreamServerTest : public ::testing::Test {
protected:
  struct Reply {
    beast::error_code error;
    unsigned status = 0;
    http::fields headers;
    Bytes body;
  };

  void serve(unsigned maxStreams = 8) {
    server.emplace(ioc, store, 0, maxStreams);
    port = server->port();
    loop = std::jthread([this] { ioc.run(); });
  }

  void TearDown() override {
    if (!server)
      return;
    asio::post(ioc, [this] { server->stop(); });
    loop.join();
  }

  void openFile(const std::string &path, AudioFormat format,
                const std::string &id = kId) {
    ASSERT_TRUE(store.open(id, fileRequest(path, format)));
  }

  beast::error_code connectTo(const char *address) {
    beast::error_code error;
    tcp::socket(client).connect({asio::ip::make_address(address), port}, error);
    return error;
  }

  tcp::socket connect() {
    tcp::socket socket(client);
    socket.connect({asio::ip::address_v4::loopback(), port});
    return socket;
  }

  static void ask(tcp::socket &socket, const std::string &target,
                  http::verb method = http::verb::get, unsigned version = 11) {
    http::request<http::empty_body> request{method, target, version};
    request.set(http::field::host, "localhost");
    request.set(http::field::range, "bytes=0-99");
    http::write(socket, request);
  }

  Reply fetch(const std::string &target, http::verb method = http::verb::get,
              unsigned version = 11) {
    auto socket = connect();
    ask(socket, target, method, version);
    beast::flat_buffer buffer;
    http::response_parser<http::vector_body<uint8_t>> parser;
    parser.body_limit(boost::none);
    parser.skip(method == http::verb::head);
    Reply reply;
    http::read(socket, buffer, parser, reply.error);
    reply.status = parser.get().result_int();
    reply.headers = parser.get().base();
    reply.body = parser.get().body();
    return reply;
  }

  TranscodeStore store;
  asio::io_context ioc, client;
  std::optional<StreamServer> server;
  uint16_t port = 0;
  std::jthread loop;
};

TEST_F(StreamServerTest, ListensOnLocalhostOnly) {
  serve();
  EXPECT_FALSE(connectTo("127.0.0.1"));
  // Local too, but reached only by a listener on every address.
  EXPECT_EQ(connectTo("127.0.0.2"), asio::error::connection_refused);
}

TEST_F(StreamServerTest, StreamsAWholeTranscodeEveryTime) {
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  const auto expected =
      transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac));

  for (int i = 0; i < 2; ++i) {
    const auto reply = fetch("/stream/" + kId);
    EXPECT_FALSE(reply.error) << reply.error.message();
    EXPECT_EQ(reply.status, 200u);
    EXPECT_EQ(reply.headers[http::field::content_type], "audio/flac");
    EXPECT_EQ(reply.headers[http::field::accept_ranges], "none");
    EXPECT_EQ(reply.body, expected);
  }
}

TEST_F(StreamServerTest, StreamsToAnHttp10ClientUntilItCloses) {
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  const auto reply = fetch("/stream/" + kId, http::verb::get, 10);
  EXPECT_EQ(reply.headers.count(http::field::transfer_encoding), 0u);
  EXPECT_EQ(reply.body,
            transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac)));
}

TEST_F(StreamServerTest, HeadStatesTheTypeWithoutRunningAnything) {
  serve();
  openFile("/nonexistent.flac", FormatFlac);
  const auto reply = fetch("/stream/" + kId, http::verb::head);
  EXPECT_EQ(reply.status, 200u);
  EXPECT_EQ(reply.headers[http::field::content_type], "audio/flac");
}

TEST_F(StreamServerTest, RefusesWhatItDoesNotServe) {
  serve();
  openFile("/nonexistent.flac", FormatFlac);
  EXPECT_EQ(fetch("/stream/unknown").status, 404u);
  EXPECT_EQ(fetch("/").status, 404u);
  EXPECT_EQ(fetch("/stream/" + kId, http::verb::delete_).status, 405u);
  const auto unreadable = fetch("/stream/" + kId);
  EXPECT_EQ(unreadable.status, 502u);
  EXPECT_EQ(std::string(unreadable.body.begin(), unreadable.body.end()),
            "The source could not be read\n");
  store.close(kId);
  EXPECT_EQ(fetch("/stream/" + kId).status, 404u);
}

TEST_F(StreamServerTest, ManyTracksRunAtOnceWithoutTouchingEachOther) {
  serve();
  LocalHttpServer stalling(testFile("tone440.flac"));
  TranscodeRequest stalled;
  stalled.uri = stalling.url("/stall");
  stalled.format = FormatFlac;
  ASSERT_TRUE(store.open("stalled-0123456789", stalled));
  auto stuck = connect();
  ask(stuck, "/stream/stalled-0123456789");

  const std::vector<std::pair<std::string, AudioFormat>> tracks{
      {testFile("tone440.flac"), FormatFlac},
      {testFile("tone880.flac"), FormatFlac},
      {testData("ladder.mp3"), FormatMpeg},
      {testData("ladder.ogg"), FormatVorbis},
      {"/nonexistent.flac", FormatFlac},
      {testData("ladder.mpc"), FormatMusepack}};
  std::vector<std::future<Bytes>> bodies;
  for (size_t i = 0; i < tracks.size(); ++i) {
    const auto id = "track-0123456789-" + std::to_string(i);
    openFile(tracks[i].first, tracks[i].second, id);
    bodies.push_back(std::async(std::launch::async, [this, id] {
      return fetch("/stream/" + id).body;
    }));
  }
  for (size_t i = 0; i < tracks.size(); ++i) {
    SCOPED_TRACE(tracks[i].first);
    const auto body = bodies[i].get();
    if (tracks[i].first.starts_with("/nonexistent"))
      continue;
    EXPECT_EQ(body,
              transcodeAll(fileRequest(tracks[i].first, tracks[i].second)));
  }
}

TEST_F(StreamServerTest, OneTooManyIsAskedToComeBack) {
  serve(1);
  LocalHttpServer stalling(testFile("tone440.flac"));
  TranscodeRequest stalled;
  stalled.uri = stalling.url("/stall");
  stalled.format = FormatFlac;
  ASSERT_TRUE(store.open("stalled-0123456789", stalled));
  auto stuck = connect();
  ask(stuck, "/stream/stalled-0123456789");
  while (!stalling.requestsTo("/stall"))
    std::this_thread::sleep_for(5ms);
  openFile(testFile("tone440.flac"), FormatFlac);

  EXPECT_EQ(fetch("/stream/" + kId).status, 503u);

  store.close("stalled-0123456789");
  const auto deadline = std::chrono::steady_clock::now() + 5s;
  unsigned status = 503;
  while (status == 503 && std::chrono::steady_clock::now() < deadline)
    status = fetch("/stream/" + kId).status;
  EXPECT_EQ(status, 200u);
}

TEST_F(StreamServerTest, ClosingCutsOffAReaderWhoCanTellItWasCut) {
  serve();
  // Long enough that the server blocks on a client that does not read.
  auto request = fileRequest(testFile("silence30.flac"), FormatFlac);
  request.output = {OutputCodec::Wav, 192000, 2, 32};
  ASSERT_TRUE(store.open(kId, request));
  auto socket = connect();
  ask(socket, "/stream/" + kId);
  socket.wait(tcp::socket::wait_read);
  std::this_thread::sleep_for(100ms);

  store.close(kId);

  beast::flat_buffer buffer;
  http::response_parser<http::vector_body<uint8_t>> parser;
  parser.body_limit(boost::none);
  beast::error_code error;
  http::read(socket, buffer, parser, error);
  EXPECT_TRUE(error);
  EXPECT_FALSE(parser.is_done());
}

TEST_F(StreamServerTest, StopsWhileClientsHoldItUp) {
  serve();
  auto request = fileRequest(testFile("silence30.flac"), FormatFlac);
  request.output = {OutputCodec::Wav, 192000, 2, 32};
  ASSERT_TRUE(store.open(kId, request));
  auto unread = connect();
  ask(unread, "/stream/" + kId);
  auto silent = connect();
  std::this_thread::sleep_for(100ms);

  const auto began = std::chrono::steady_clock::now();
  asio::post(ioc, [this] { server->stop(); });
  loop.join();
  server.reset();
  EXPECT_LT(std::chrono::steady_clock::now() - began, 3s);
}

TEST_F(StreamServerTest, TheRenderersOwnHttpInputPlaysIt) {
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  const auto input = std::make_shared<AudioGraphHttpStream>(
      1, "http://127.0.0.1:" + std::to_string(port) + "/stream/" + kId, 768000,
      384000);
  FlacStreamDecoder decoder(1, 1 << 20);
  decoder.connectTo(input);
  EXPECT_EQ(drain(decoder).pcm, decodeFlac(testFile("tone440.flac")).pcm);
  decoder.disconnect(input);
}
