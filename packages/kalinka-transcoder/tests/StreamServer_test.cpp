#include "StreamServer.h"

#include "AudioGraphHttpStream.h"
#include "ControlServer.h"
#include "LocalHttpServer.h"
#include "TestAudio.h"
#include "kalinka/transcoder/v1/transcoder.pb.h"

#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>
#include <boost/beast/websocket.hpp>

#include <fcntl.h>
#include <sys/resource.h>
#include <unistd.h>

#include <future>
#include <thread>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;
using namespace std::chrono_literals;
namespace transcoder_pb = kalinka::transcoder::v1;

namespace {
const std::string kId = "0123456789abcdefABCDEF_-";

/// Holds every descriptor the process may still open.
class DescriptorShortage {
public:
  DescriptorShortage() {
    getrlimit(RLIMIT_NOFILE, &before);
    auto few = before;
    few.rlim_cur = 128;
    setrlimit(RLIMIT_NOFILE, &few);
    for (int one; (one = ::open("/dev/null", O_RDONLY | O_CLOEXEC)) >= 0;)
      held.push_back(one);
  }
  ~DescriptorShortage() {
    while (!held.empty())
      giveOneBack();
    setrlimit(RLIMIT_NOFILE, &before);
  }
  void giveOneBack() {
    ::close(held.back());
    held.pop_back();
  }

private:
  rlimit before{};
  std::vector<int> held;
};
} // namespace

class StreamServerTest : public ::testing::Test {
protected:
  struct Reply {
    beast::error_code error;
    unsigned status = 0;
    http::fields headers;
    Bytes body;
  };

  void serve(unsigned maxStreams = 8) {
    store.emplace(maxStreams);
    server.emplace(ioc, *store, 0);
    port = server->port();
    loop = std::jthread([this] { ioc.run(); });
  }

  void TearDown() override {
    if (!server)
      return;
    stop();
  }

  /// Stops what serves, from the thread it belongs to, and waits for it.
  virtual void stop() {
    if (loop.joinable()) {
      asio::post(ioc, [this] { server->stop(); });
      loop.join();
    }
  }

  void openFile(const std::string &path, AudioFormat format,
                const std::string &id = kId) {
    ASSERT_TRUE(store->open(id, fileRequest(path, format)));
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

  std::optional<TranscodeStore> store;
  asio::io_context ioc, client;
  std::optional<StreamServer> server;
  uint16_t port = 0;
  std::jthread loop;
};

TEST_F(StreamServerTest, ListensOnEveryAddress) {
  serve();
  EXPECT_FALSE(connectTo("127.0.0.1"));
  EXPECT_FALSE(connectTo("127.0.0.2"));
  if (const auto error = connectTo("::1"))
    EXPECT_NE(error, asio::error::connection_refused);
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
    EXPECT_EQ(reply.headers[http::field::access_control_allow_origin], "*");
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
  store->close(kId);
  EXPECT_EQ(fetch("/stream/" + kId).status, 404u);
}

TEST_F(StreamServerTest, ManyTracksRunAtOnceWithoutTouchingEachOther) {
  serve();
  LocalHttpServer stalling(testFile("tone440.flac"));
  TranscodeRequest stalled;
  stalled.uri = stalling.url("/stall");
  stalled.format = FormatFlac;
  ASSERT_TRUE(store->open("stalled-0123456789", stalled));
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
  ASSERT_TRUE(store->open("stalled-0123456789", stalled));
  auto stuck = connect();
  ask(stuck, "/stream/stalled-0123456789");
  while (!stalling.requestsTo("/stall"))
    std::this_thread::sleep_for(5ms);

  EXPECT_EQ(fetch("/stream/stalled-0123456789").status, 503u);
  const auto refused =
      store->open(kId, fileRequest(testFile("tone440.flac"), FormatFlac));
  ASSERT_FALSE(refused);
  EXPECT_EQ(refused.error().reason, Refusal::Reason::Busy);

  store->close("stalled-0123456789");
  const auto deadline = std::chrono::steady_clock::now() + 5s;
  while (!store->open(kId, fileRequest(testFile("tone440.flac"), FormatFlac)) &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(5ms);
  EXPECT_EQ(fetch("/stream/" + kId).status, 200u);
}

TEST_F(StreamServerTest, ClosingCutsOffAReaderWhoCanTellItWasCut) {
  serve();
  // Long enough that the server blocks on a client that does not read.
  auto request = fileRequest(testFile("silence30.flac"), FormatFlac);
  request.output = {OutputCodec::Wav, 192000, 2, 32};
  ASSERT_TRUE(store->open(kId, request));
  auto socket = connect();
  ask(socket, "/stream/" + kId);
  socket.wait(tcp::socket::wait_read);
  std::this_thread::sleep_for(100ms);

  store->close(kId);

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
  ASSERT_TRUE(store->open(kId, request));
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

TEST_F(StreamServerTest, ThePreparedRunGoesToTheFirstReader) {
  serve();
  LocalHttpServer source(testFile("tone440.flac"));
  TranscodeRequest request;
  request.uri = source.url("/whole");
  request.format = FormatFlac;
  const auto opened = store->open(kId, request);
  ASSERT_TRUE(opened);
  EXPECT_EQ((*opened)->prepare().source.sampleRate, 44100u);
  const auto asked = source.requestsTo("/whole");
  EXPECT_GT(asked, 0);

  const auto first = fetch("/stream/" + kId).body;
  EXPECT_EQ(source.requestsTo("/whole"), asked);
  EXPECT_EQ(first,
            transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac)));
  EXPECT_EQ(fetch("/stream/" + kId).body, first);
  EXPECT_GT(source.requestsTo("/whole"), asked);
}

TEST_F(StreamServerTest, AnEarlyReaderWaitsForTheSourceToOpen) {
  serve();
  LocalHttpServer source(testFile("tone440.flac"));
  TranscodeRequest request;
  request.uri = source.url("/whole");
  request.format = FormatFlac;
  const auto opened = store->open(kId, request);
  ASSERT_TRUE(opened);
  (*opened)->willPrepare();
  auto body = std::async(std::launch::async,
                         [this] { return fetch("/stream/" + kId).body; });
  std::this_thread::sleep_for(100ms);
  EXPECT_EQ(source.requestsTo("/whole"), 0);

  (*opened)->prepare();
  const auto asked = source.requestsTo("/whole");

  EXPECT_EQ(body.get(),
            transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac)));
  EXPECT_EQ(source.requestsTo("/whole"), asked);
}

TEST_F(StreamServerTest, AnEarlyReaderIsCutOffWhenTheSourceDoesNotOpen) {
  serve();
  const auto opened =
      store->open(kId, fileRequest("/nonexistent.flac", FormatFlac));
  ASSERT_TRUE(opened);
  (*opened)->willPrepare();
  auto reply = std::async(std::launch::async,
                          [this] { return fetch("/stream/" + kId); });
  std::this_thread::sleep_for(100ms);
  EXPECT_THROW((*opened)->prepare(), std::runtime_error);
  store->close(kId);
  EXPECT_TRUE(reply.get().error);
}

TEST_F(StreamServerTest, OutlastsAShortageOfDescriptors) {
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  tcp::socket early(client, tcp::v4());
  {
    DescriptorShortage shortage;
    // Enough to accept this one, and nothing to be ready for the next.
    shortage.giveOneBack();
    early.connect({asio::ip::address_v4::loopback(), port});
    std::this_thread::sleep_for(300ms);
  }
  EXPECT_EQ(fetch("/stream/" + kId).status, 200u);
}

TEST_F(StreamServerTest, StopsDuringAShortageOfDescriptors) {
  const tcp::socket readied(ioc);
  DescriptorShortage shortage;
  // Enough to listen, and nothing to be ready for a client.
  shortage.giveOneBack();
  serve();

  // The next attempt falls due before the stop, but runs after it.
  asio::post(ioc, [this] {
    std::this_thread::sleep_for(250ms);
    asio::post(ioc, [this] { server->stop(); });
  });
  loop.join();
  server.reset();
}

/// A Core's end of the connection.
class StreamServerCoreTest : public StreamServerTest {
protected:
  using local = asio::local::stream_protocol;
  using Socket = beast::websocket::stream<local::socket>;

  void serve() {
    StreamServerTest::serve();
    asio::post(ioc, asio::use_future(
                        [this] { control.emplace(ioc, *store, path, port); }))
        .get();
  }

  void stop() override {
    if (loop.joinable())
      asio::post(ioc, [this] { control->stop(); });
    StreamServerTest::stop();
  }

  Socket connectCore() {
    Socket core(client);
    core.next_layer().connect({path});
    core.handshake("localhost", "/v1");
    core.binary(true);
    EXPECT_EQ(hear(core).ready().audio_port(), port);
    return core;
  }

  static void tell(Socket &core, const transcoder_pb::Envelope &envelope) {
    core.write(asio::buffer(envelope.SerializeAsString()));
  }

  static void open(Socket &core, const std::string &id,
                   const std::string &uri) {
    transcoder_pb::Envelope envelope;
    auto &message = *envelope.mutable_open();
    message.set_stream_id(id);
    message.mutable_source()->set_uri(uri);
    message.mutable_source()->set_mime_type("audio/flac");
    message.mutable_output()->set_media_type("audio/flac");
    tell(core, envelope);
  }

  static transcoder_pb::Envelope hear(Socket &core) {
    beast::flat_buffer buffer;
    core.read(buffer);
    transcoder_pb::Envelope envelope;
    EXPECT_TRUE(
        envelope.ParseFromString(beast::buffers_to_string(buffer.data())));
    return envelope.has_accepted() ? hear(core) : envelope;
  }

  ScratchDir dir;
  const std::string path = dir.path("run/control.sock");
  std::optional<ControlServer> control;
};

TEST_F(StreamServerCoreTest, OpensAStreamWhileAnotherSourceHangs) {
  serve();
  LocalHttpServer stalling(testFile("tone440.flac"));
  auto core = connectCore();
  open(core, "stalled-0123456789", stalling.url("/stall"));
  open(core, kId, "file://" + testFile("tone440.flac"));

  const auto opened = hear(core).opened();

  EXPECT_EQ(opened.stream_id(), kId);
  const auto reply = fetch("/stream/" + kId);
  EXPECT_EQ(reply.status, 200u);
  EXPECT_EQ(reply.headers[http::field::content_type], opened.media_type());
  EXPECT_EQ(reply.body,
            transcodeAll(fileRequest(testFile("tone440.flac"), FormatFlac)));
}

TEST_F(StreamServerCoreTest, WhatACoreOpenedEndsWithItsConnectionAlone) {
  serve();
  auto leaving = connectCore();
  auto staying = connectCore();
  open(leaving, "leaving-0123456789", "file://" + testFile("tone440.flac"));
  open(staying, "staying-0123456789", "file://" + testFile("tone440.flac"));
  hear(leaving);
  hear(staying);

  leaving.close(beast::websocket::close_code::normal);

  const auto deadline = std::chrono::steady_clock::now() + 5s;
  while (store->find("leaving-0123456789") &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(5ms);
  EXPECT_EQ(fetch("/stream/leaving-0123456789").status, 404u);
  EXPECT_EQ(fetch("/stream/staying-0123456789").status, 200u);
}

TEST_F(StreamServerCoreTest, AReaderMayOutliveTheCoreThatOpenedItsStream) {
  serve();
  auto core = connectCore();
  open(core, kId, "file://" + testFile("tone440.flac"));
  hear(core);
  auto reading = store->find(kId);
  ASSERT_TRUE(reading);

  stop();

  EXPECT_FALSE(store->find(kId));
  reading->failed("The source broke off");
  reading.reset();
}

TEST_F(StreamServerCoreTest, OnlyTheSocketTakesOrders) {
  serve();
  EXPECT_EQ(fetch("/v1").status, 404u);
  beast::websocket::stream<tcp::socket> stranger(connect());
  beast::error_code error;
  stranger.handshake("127.0.0.1", "/v1", error);
  EXPECT_EQ(error, beast::websocket::error::upgrade_declined);
}

TEST_F(StreamServerCoreTest, TheSocketIsForThisUserAlone) {
  namespace fs = std::filesystem;
  serve();
  EXPECT_EQ(fs::status(path).permissions(),
            fs::perms::owner_read | fs::perms::owner_write);
  EXPECT_EQ(fs::status(fs::path(path).parent_path()).permissions(),
            fs::perms::owner_all);
  stop();
  EXPECT_FALSE(fs::exists(path));
}

TEST_F(StreamServerCoreTest, TheSocketMayBeNamedWithoutADirectory) {
  namespace fs = std::filesystem;
  serve();
  const auto before = fs::current_path();
  fs::current_path(fs::path(path).parent_path());
  asio::io_context other;
  EXPECT_NO_THROW({
    ControlServer bare(other, *store, "bare.sock", 1);
    EXPECT_TRUE(fs::is_socket("bare.sock"));
  });
  fs::current_path(before);
}

TEST_F(StreamServerCoreTest, ReplacesTheSocketOfOneThatIsGone) {
  std::filesystem::create_directories(
      std::filesystem::path(path).parent_path());
  {
    local::acceptor gone(client, {path});
  }
  ASSERT_TRUE(std::filesystem::exists(path));
  serve();
  connectCore();
}

TEST_F(StreamServerCoreTest, LeavesTheSocketOfARunningOneAlone) {
  serve();
  asio::io_context second;
  EXPECT_THROW(ControlServer(second, *store, path, 1),
               boost::system::system_error);
  connectCore();
}

TEST_F(StreamServerCoreTest, AnotherVersionIsHungUpOn) {
  serve();
  Socket core(client);
  core.next_layer().connect({path});
  beast::error_code error;
  core.handshake("localhost", "/v2", error);
  EXPECT_TRUE(error);
}

TEST_F(StreamServerCoreTest, StopsWithACoreConnectedAndASourceHanging) {
  serve();
  LocalHttpServer stalling(testFile("tone440.flac"));
  auto core = connectCore();
  open(core, "stalled-0123456789", stalling.url("/stall"));
  while (!stalling.requestsTo("/stall"))
    std::this_thread::sleep_for(5ms);

  const auto began = std::chrono::steady_clock::now();
  stop();
  EXPECT_LT(std::chrono::steady_clock::now() - began, 3s);
}
