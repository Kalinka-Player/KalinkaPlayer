#include "StreamServer.h"

#include "AudioGraphHttpStream.h"
#include "CapturedLog.h"
#include "ControlServer.h"
#include "LocalHttpServer.h"
#include "SigmaDelta.h"
#include "Signals.h"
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

  auto retryPlayback(const std::string &id, const TranscodeRequest &track) {
    const auto until = std::chrono::steady_clock::now() + 250ms;
    auto result = store->open(id, track);
    while (!result && result.error().reason == Refusal::Reason::Busy &&
           std::chrono::steady_clock::now() < until) {
      std::this_thread::sleep_for(5ms);
      result = store->open(id, track);
    }
    return result;
  }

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
                  http::verb method = http::verb::get, unsigned version = 11,
                  std::string_view range = "bytes=0-99") {
    http::request<http::empty_body> request{method, target, version};
    request.set(http::field::host, "localhost");
    if (!range.empty())
      request.set(http::field::range, range);
    http::write(socket, request);
  }

  Reply fetch(const std::string &target, http::verb method = http::verb::get,
              unsigned version = 11, std::string_view range = "bytes=0-99") {
    auto socket = connect();
    ask(socket, target, method, version, range);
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

TEST_F(StreamServerTest, ReportsFirstDeliveryWithoutTheStreamAddress) {
  CapturedLog log;
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  ASSERT_EQ(fetch("/stream/" + kId).status, 200u);
  const auto lines = log.str();
  EXPECT_NE(lines.find("Decoder ready in "), std::string::npos);
  EXPECT_NE(lines.find("First audio block sent in "), std::string::npos);
  EXPECT_EQ(lines.find("/stream/" + kId), std::string::npos);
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

static void checkRendererFlac(uint16_t port) {
  const auto input = std::make_shared<AudioGraphHttpStream>(
      1, "http://127.0.0.1:" + std::to_string(port) + "/stream/" + kId, 768000,
      384000);
  FlacStreamDecoder decoder(1, 1 << 20);
  decoder.connectTo(input);
  EXPECT_EQ(drain(decoder).pcm, decodeFlac(testFile("tone440.flac")).pcm);
  decoder.disconnect(input);
}

TEST_F(StreamServerTest, TheRenderersOwnHttpInputPlaysIt) {
  serve();
  openFile(testFile("tone440.flac"), FormatFlac);
  checkRendererFlac(port);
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

  void serve(unsigned limit = 8) {
    StreamServerTest::serve(limit);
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

/// Direct HTTP playback from the share provided by the Samba test runner.
class SmbPassthroughTest : public StreamServerCoreTest {
protected:
  void SetUp() override {
    const char *host = std::getenv("KALINKA_SMB_TEST_SERVER");
    const char *root = std::getenv("KALINKA_SMB_TEST_DIR");
    if (!host || !root)
      GTEST_SKIP() << "Run scripts/test_smb.sh";
    directory = root;
    share = "smb://" + std::string(host) + "/public/";
    serve(1);
  }

  transcoder_pb::Envelope relay(Socket &core, const std::string &name,
                                const std::string &type) {
    transcoder_pb::Envelope command;
    auto &message = *command.mutable_open();
    message.set_stream_id(kId);
    message.set_smb_passthrough(true);
    message.mutable_source()->set_uri(share + name);
    message.mutable_source()->set_mime_type(type);
    tell(core, command);
    return hear(core);
  }

  std::filesystem::path directory;
  std::string share;
};

TEST_F(SmbPassthroughTest, PlaysOnNativeRenderer) {
  std::filesystem::copy_file(testFile("tone440.flac"), directory / "album.flac",
                             std::filesystem::copy_options::overwrite_existing);
  auto core = connectCore();
  ASSERT_TRUE(relay(core, "album.flac", "audio/flac").has_opened());
  checkRendererFlac(port);
}

TEST_F(SmbPassthroughTest, ServesOriginalFileAcrossRangeRequests) {
  Bytes original(900003);
  for (size_t i = 0; i < original.size(); ++i)
    original[i] = uint8_t(i * 17 + i / 179);
  std::ofstream(directory / "opaque.dsf", std::ios::binary)
      .write(reinterpret_cast<const char *>(original.data()), original.size());

  auto core = connectCore();
  const auto opened = relay(core, "opaque.dsf", "audio/dsd");
  ASSERT_TRUE(opened.has_opened());
  EXPECT_EQ(opened.opened().media_type(), "audio/dsd");
  EXPECT_FALSE(opened.opened().has_output_format());
  const auto target = "/stream/" + kId;
  const auto head = fetch(target, http::verb::head, 11, "");
  EXPECT_EQ(head.status, 200u);
  EXPECT_EQ(head.headers[http::field::content_length], "900003");
  EXPECT_EQ(head.headers[http::field::content_type], "audio/dsd");
  EXPECT_EQ(head.headers[http::field::accept_ranges], "bytes");
  EXPECT_TRUE(head.body.empty());
  open(core, "another-0123456789", "file://" + testFile("tone440.flac"));
  EXPECT_EQ(hear(core).refused().reason(), transcoder_pb::Refused::REASON_BUSY);

  const auto get = [&](std::string_view range) {
    return fetch(target, http::verb::get, 11, range);
  };
  const auto middle = get("bytes=65533-654331");
  EXPECT_EQ(middle.status, 206u);
  EXPECT_EQ(middle.headers[http::field::content_range],
            "bytes 65533-654331/900003");
  EXPECT_EQ(middle.headers[http::field::access_control_expose_headers],
            "Content-Range, Accept-Ranges");
  EXPECT_EQ(middle.body,
            Bytes(original.begin() + 65533, original.begin() + 654332));
  for (const auto *range :
       {"bytes=899993-", "bytes=-10", "bytes=899993-999999"})
    EXPECT_EQ(get(range).body, Bytes(original.end() - 10, original.end()));
  for (const auto *range : {"bytes=900003-", "bytes=2-1", "bytes=-0",
                            "bytes=0-1,3-4", "bytes=18446744073709551616-"})
    EXPECT_EQ(get(range).status, 416u);
  EXPECT_EQ(get("bytes=0-0").body, Bytes{original.front()});
  const auto whole = get("");
  EXPECT_EQ(whole.status, 200u);
  EXPECT_EQ(whole.body, original);

  transcoder_pb::Envelope command;
  command.mutable_close()->set_stream_id(kId);
  tell(core, command);
  open(core, "another-0123456789", "file://" + testFile("tone440.flac"));
  EXPECT_TRUE(hear(core).has_opened());
  EXPECT_EQ(get("").status, 404u);
}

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

TEST_F(StreamServerTest, ContinuousAlbumOnNativeMusicReader) {
  ScratchDir scratch;
  const char *host = std::getenv("KALINKA_SMB_TEST_SERVER");
  const char *root = std::getenv("KALINKA_SMB_TEST_DIR");
  const unsigned rate = 2822400;
  const auto left = harness::SigmaDelta(7, 64).modulate(
      harness::sine(1111, rate, rate / 2, 0.4));
  const auto right = harness::SigmaDelta(7, 64).modulate(
      harness::sine(1029, rate, rate / 2, 0.3));
  auto part = [&](std::string name, size_t from, size_t to) {
    const std::vector<std::vector<uint8_t>> bits{
        {left.begin() + from, left.begin() + to},
        {right.begin() + from, right.begin() + to}};
    const auto file = scratch.write(name, harness::dsfFile(bits, rate));
    auto request = fileRequest(file, FormatDsd);
    if (root && host) {
      std::filesystem::copy_file(
          file, std::filesystem::path(root) / name,
          std::filesystem::copy_options::overwrite_existing);
      request.uri = "smb://" + std::string(host) + "/public/" + name;
    }
    return request;
  };
  const size_t split = 20001 * 8;
  auto first = part("first.dsf", 0, split);
  auto second = part("second.dsf", split, left.size());
  auto whole = part("reference.dsf", 0, left.size());
  whole.output.codec = OutputCodec::Wav;
  const auto reference = transcodeAll(whole);
  const Bytes expected(reference.begin() + 44, reference.end());
  ASSERT_EQ(expected.size(), 88200 * 6);

  serve(3);
  first.output.codec = OutputCodec::Music;
  first.generation = 9;
  first.occurrence = 1;
  auto opened = store->open(kId, first);
  ASSERT_TRUE(opened);
  const std::weak_ptr<OpenTranscode> owner = *opened;
  std::promise<uint64_t> crossed;
  (*opened)->startPlayback([&crossed, owner](const Crossing &event) {
    if (event.occurrence == 2) {
      crossed.set_value(event.frame);
      owner.lock()->offer(2, {0, 2});
    }
  });
  (*opened)->prepare();
  (*opened)->offer(1, {2, 1, second});
  auto analysis = second;
  analysis.output = whole.output;
  analysis.output.channels = 1;
  analysis.output.bits = 32;
  analysis.output.sampleRate = 48000;
  analysis.lengthMs = 100;
  analysis.approximateStart = true;
  const std::string job = kId + "job";
  ASSERT_TRUE(store->open(job, analysis));
  ASSERT_FALSE(store->open(kId + "excess", analysis));
  auto fragment =
      std::async(std::launch::async, [&] { return fetch("/stream/" + job); });
  const auto path = "/stream/" + kId + "?epoch=9";
  EXPECT_EQ(fetch("/stream/" + kId + "?epoch=8").status, 404u);
  StreamNodes graph(1, "http://127.0.0.1:" + std::to_string(port) + path, {},
                    {}, FormatMusicPcm, 0, {}, fileOrHttpInput({}));
  const auto result = drain(*graph.output());
  EXPECT_EQ(result.pcm, expected);
  auto boundary = crossed.get_future();
  ASSERT_EQ(boundary.wait_for(1s), std::future_status::ready);
  EXPECT_EQ(boundary.get(), 10000);
  EXPECT_EQ(fragment.get().body, transcodeAll(analysis));
  EXPECT_EQ(fetch(path).status, 409u);
  store->close(kId);
  EXPECT_EQ(fetch(path).status, 404u);
}

TEST_F(StreamServerTest, PreparedCueRangesUseOneVorbisStream) {
  serve(2);
  auto track = fileRequest(testData("ladder.flac"), FormatFlac);
  track.output.codec = OutputCodec::Vorbis;
  track.output.sampleRate = 44100;
  const auto whole = decodeVorbis(transcodeAll(track));
  track.generation = 1;
  track.occurrence = 1;
  auto second = track;
  track.range = FrameRange{0, 12345, 22050};
  second.range = FrameRange{12345, 132300, 22050};

  auto opened = store->open(kId, track);
  ASSERT_TRUE(opened);
  const std::weak_ptr<OpenTranscode> owner = *opened;
  auto crossed = std::make_shared<std::promise<uint64_t>>();
  (*opened)->startPlayback([owner, crossed](const Crossing &event) {
    if (event.occurrence == 2) {
      crossed->set_value(event.frame);
      owner.lock()->offer(2, {0, 2});
    }
  });
  (*opened)->prepare();
  (*opened)->offer(1, {2, 1, second});
  const auto path = "/stream/" + kId + "?epoch=1";
  StreamNodes graph(1, "http://127.0.0.1:" + std::to_string(port) + path, {},
                    {}, FormatVorbis, 0, {}, fileOrHttpInput({}));
  const auto decoded = drain(*graph.output());
  EXPECT_TRUE(decoded.info.music);
  EXPECT_EQ(decoded.pcm, whole.pcm);
  auto boundary = crossed->get_future();
  ASSERT_EQ(boundary.wait_for(1s), std::future_status::ready);
  EXPECT_EQ(boundary.get(), 24690u);
}

TEST_F(StreamServerTest, OneSlotReusesTheActiveReservationAtTheJoin) {
  serve(1);
  auto source = fileRequest(testFile("tone440.flac"), FormatFlac);
  source.generation = 1;
  source.occurrence = 1;
  auto opened = store->open(kId, source);
  ASSERT_TRUE(opened);
  const std::weak_ptr<OpenTranscode> owner = *opened;
  (*opened)->startPlayback([owner](const Crossing &event) {
    if (event.occurrence)
      owner.lock()->offer(2, {0, 2});
  });
  (*opened)->prepare();
  (*opened)->offer(1, {2, 1, source});
  auto expected = decodeFlac(testFile("tone440.flac")).pcm;
  const auto tail = expected;
  expected.insert(expected.end(), tail.begin(), tail.end());
  EXPECT_EQ(fetch("/stream/" + kId + "?epoch=2").status, 404u);
  const auto path = "/stream/" + kId + "?epoch=1";
  StreamNodes graph(1, "http://127.0.0.1:" + std::to_string(port) + path, {},
                    {}, FormatFlac, 0, {}, fileOrHttpInput({}));
  const auto result = drain(*graph.output());
  EXPECT_TRUE(result.info.music);
  EXPECT_EQ(result.info.prebufferMs, 40u);
  EXPECT_EQ(result.pcm, expected);
}

TEST_F(StreamServerTest, MusicSeekCarriesHistoryOutsideThePresentationClock) {
  serve(2);
  auto track = fileRequest(testData("ladder.flac"), FormatFlac);
  track.output.sampleRate = 48000;
  track.output.bits = 16;
  const auto whole = decodeFlac(transcodeAll(track));
  ASSERT_EQ(whole.info.format.channels, 2u);
  constexpr uint64_t target = 97723;
  constexpr uint32_t history = 4711;
  const auto suffix = whole.pcm.size() / 4 - target;
  const Bytes expected(whole.pcm.begin() + (target - history) * 4,
                       whole.pcm.end());
  track.occurrence = 1;
  track.outputFrame = target;
  track.historyByRate = {{44100, 13}, {48000, history}};
  for (const auto &[codec, format] : {
           std::pair{OutputCodec::Music, FormatMusicPcm},
           std::pair{OutputCodec::Flac, FormatFlac},
           std::pair{OutputCodec::Vorbis, FormatVorbis}}) {
    track.output.codec = codec;
    const auto epoch = std::to_string(++track.generation);
    const auto id = kId + epoch;
    auto opened = store->open(id, track);
    ASSERT_TRUE(opened);
    auto crossed = std::make_shared<std::promise<uint64_t>>();
    (*opened)->startPlayback(
        [crossed](const Crossing &event) { crossed->set_value(event.frame); });
    const auto described = (*opened)->prepare();
    EXPECT_EQ(described.historyFrames, history);
    EXPECT_EQ(described.durationMs, suffix * 1000 / 48000);
    (*opened)->offer(1, {0, 1});
    const auto url = "http://127.0.0.1:" + std::to_string(port) + "/stream/" +
                     id + "?epoch=" + epoch;
    StreamNodes graph(1, url, {}, {}, format, 0, {}, fileOrHttpInput({}));
    const auto decoded = drain(*graph.output());
    EXPECT_TRUE(decoded.info.music);
    EXPECT_EQ(decoded.info.musicHistoryFrames, history);
    EXPECT_EQ(decoded.info.prebufferMs, 40u);
    EXPECT_EQ(decoded.pcm.size(), expected.size());
    if (codec == OutputCodec::Vorbis) {
      EXPECT_EQ(decoded.pcm, decodeVorbis(transcodeAll(track)).pcm);
    } else {
      EXPECT_EQ(decoded.pcm, expected);
    }
    auto boundary = crossed->get_future();
    ASSERT_EQ(boundary.wait_for(1s), std::future_status::ready);
    EXPECT_EQ(boundary.get(), suffix);
    store->close(id);
  }
}

TEST_F(StreamServerTest, PlaybackCanReclaimSpeculativeCapacity) {
  serve(2);
  auto track = fileRequest(testFile("tone440.flac"), FormatFlac);
  track.generation = 1;
  track.occurrence = 1;
  auto first = store->open(kId, track);
  ASSERT_TRUE(first);
  const std::weak_ptr<OpenTranscode> owner = *first;
  (*first)->startPlayback([owner](const Crossing &event) {
    if (event.occurrence)
      owner.lock()->offer(2, {0, 2});
  });
  (*first)->prepare();
  (*first)->offer(1, {2, 1, track});
  auto analysis = fileRequest(testFile("tone880.flac"), FormatFlac);
  EXPECT_FALSE(store->open(kId + "job", analysis));
  track.generation = 2;
  auto second = retryPlayback(kId + "next", track);
  ASSERT_TRUE(second);
  EXPECT_FALSE(store->open(kId + "job", analysis));
  const auto reference = decodeFlac(testFile("tone440.flac")).pcm;
  auto joined = reference;
  joined.insert(joined.end(), reference.begin(), reference.end());
  EXPECT_EQ(decodeFlac(fetch("/stream/" + kId).body).pcm, joined);
}

TEST_F(StreamServerTest, ADisconnectedPausedReaderReturnsItsSlots) {
  serve(2);
  auto track = fileRequest(testFile("tone440.flac"), FormatFlac);
  track.generation = 1;
  track.occurrence = 1;
  auto failed = std::make_shared<std::promise<std::string>>();
  auto result = failed->get_future();
  auto opened = store->open(kId, track, [failed](const auto &message) {
    failed->set_value(message);
  });
  ASSERT_TRUE(opened);
  (*opened)->startPlayback([](const Crossing &) {});
  (*opened)->prepare();
  (*opened)->offer(1, {2, 1, track});
  (*opened)->pause(true);
  auto socket = connect();
  ask(socket, "/stream/" + kId);
  ASSERT_TRUE((*opened)->awaitReader(1s));
  socket.close();
  ASSERT_EQ(result.wait_for(2s), std::future_status::ready);
  EXPECT_FALSE(result.get().empty());
  ASSERT_TRUE(retryPlayback(kId + "next", track));
  ASSERT_TRUE(retryPlayback(kId + "other", track));
}

TEST_F(StreamServerTest, ASeekReclaimsTheOnlySlotFromAPausedReader) {
  serve(1);
  auto source = fileRequest(testFile("tone440.flac"), FormatFlac);
  source.generation = 1;
  source.occurrence = 1;
  auto old = store->open(kId, source);
  ASSERT_TRUE(old);
  (*old)->startPlayback([](const Crossing &) {});
  (*old)->prepare();
  (*old)->pause(true);
  auto reader =
      std::async(std::launch::async, [&] { return fetch("/stream/" + kId); });
  const bool taken = (*old)->awaitReader(1s);
  EXPECT_TRUE(taken);
  EXPECT_FALSE(store->open(kId + "job",
                           fileRequest(testFile("tone440.flac"), FormatFlac)));
  store->close(kId);
  source.generation = 2;
  source.outputFrame = 1;
  auto next = retryPlayback(kId + "next", source);
  ASSERT_TRUE(next);
  (*next)->startPlayback([](const Crossing &) {});
  (*next)->prepare();
  (*next)->offer(1, {0, 1});
  EXPECT_TRUE(reader.get().error);
  const auto reference = decodeFlac(testFile("tone440.flac"));
  const auto &format = reference.info.format;
  const auto frame = format.channels * sampleSize(format.sampleFormat);
  EXPECT_EQ(decodeFlac(fetch("/stream/" + kId + "next").body).pcm,
            Bytes(reference.pcm.begin() + frame, reference.pcm.end()));
}
