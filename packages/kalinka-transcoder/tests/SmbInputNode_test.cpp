#include "SmbInputNode.h"

#include "TestAudio.h"

#include <boost/asio.hpp>

#include <array>
#include <cstdlib>
#include <deque>
#include <random>
#include <thread>

namespace asio = boost::asio;
using namespace std::chrono_literals;

namespace {
/**
 * @brief Stands between one client and a server, and delivers what either
 * sends a while later, as a distant or busy network does.
 */
class SlowLink {
public:
  SlowLink(const std::string &server, std::chrono::milliseconds delay)
      : delay(delay), acceptor(ioc, {asio::ip::address_v4::loopback(), 0}) {
    const auto colon = server.rfind(':');
    asio::connect(far, asio::ip::tcp::resolver(ioc).resolve(
                           server.substr(0, colon), server.substr(colon + 1)));
    acceptor.async_accept(near, [this](boost::system::error_code error) {
      if (error)
        return;
      for (auto *socket : {&near, &far})
        socket->set_option(asio::ip::tcp::no_delay(true));
      pass(near, far, toFar);
      pass(far, near, toNear);
    });
    runner = std::jthread([this] { ioc.run(); });
  }
  ~SlowLink() { ioc.stop(); }

  std::string address() const {
    return "127.0.0.1:" + std::to_string(acceptor.local_endpoint().port());
  }

private:
  using Socket = asio::ip::tcp::socket;
  struct Direction {
    std::array<uint8_t, 65536> buffer;
    std::deque<Bytes> late;
    bool writing = false;
  };

  const std::chrono::milliseconds delay;
  asio::io_context ioc;
  asio::ip::tcp::acceptor acceptor;
  Socket near{ioc}, far{ioc};
  Direction toFar, toNear;
  std::jthread runner; ///< Last, so it ends before what it uses goes.

  void pass(Socket &from, Socket &to, Direction &way) {
    from.async_read_some(
        asio::buffer(way.buffer),
        [&, this](boost::system::error_code error, size_t bytes) {
          if (error)
            return;
          auto timer = std::make_shared<asio::steady_timer>(ioc, delay);
          timer->async_wait([&, this, timer,
                             data = Bytes(way.buffer.begin(),
                                          way.buffer.begin() + long(bytes))](
                                boost::system::error_code) mutable {
            way.late.push_back(std::move(data));
            deliver(to, way);
          });
          pass(from, to, way);
        });
  }

  void deliver(Socket &to, Direction &way) {
    if (way.writing || way.late.empty())
      return;
    way.writing = true;
    asio::async_write(to, asio::buffer(way.late.front()),
                      [&, this](boost::system::error_code error, size_t) {
                        way.writing = false;
                        way.late.pop_front();
                        if (!error)
                          deliver(to, way);
                      });
  }
};
} // namespace

TEST(SmbUri, NamesAFileOnAShare) {
  const auto plain = parseSmbUri("smb://nas/music/a/b c%20.flac");
  ASSERT_TRUE(plain);
  EXPECT_EQ(plain->server, "nas");
  EXPECT_EQ(plain->share, "music");
  EXPECT_EQ(plain->path, "a/b c%20.flac");
  EXPECT_EQ(parseSmbUri("smb://[::1]:1445/m/x")->server, "[::1]:1445");
  for (const auto *uri :
       {"", "smb://", "smb://nas", "smb://nas/", "smb://nas/m", "smb://nas/m/",
        "smb:///m/x", "smb://nas//x", "http://nas/m/x"})
    EXPECT_FALSE(parseSmbUri(uri)) << uri;
}

TEST(SmbInputNode, AServerThatIsNotThereIsAnError) {
  asio::io_context ioc;
  asio::ip::tcp::acceptor taken(ioc, {asio::ip::address_v4::loopback(), 0});
  const auto port = taken.local_endpoint().port();
  taken.close();
  SmbInputNode node(1, "smb://127.0.0.1:" + std::to_string(port) + "/m/x", {});

  EXPECT_EQ(node.waitForDataFor({}, 5s, 1), 0u);
  EXPECT_EQ(node.getState().state, AudioGraphNodeState::ERROR);
  EXPECT_EQ(node.seekTo(5), size_t(-1));
}

TEST(SmbInputNode, GoesAtOnceWhileAServerKeepsItWaiting) {
  asio::io_context ioc;
  asio::ip::tcp::acceptor silent(ioc, {asio::ip::address_v4::loopback(), 0});
  auto node = std::make_unique<SmbInputNode>(
      1,
      "smb://127.0.0.1:" + std::to_string(silent.local_endpoint().port()) +
          "/m/x",
      SmbCredentials{});
  EXPECT_EQ(node->waitForDataFor({}, 200ms, 1), 0u);
  EXPECT_EQ(node->getState().state, AudioGraphNodeState::PREPARING);

  const auto began = std::chrono::steady_clock::now();
  node.reset();
  EXPECT_LT(std::chrono::steady_clock::now() - began, 2s);
}

/**
 * @brief Runs against a real server, which scripts/test_smb.sh starts.
 *
 * KALINKA_SMB_TEST_SERVER is its host:port, and KALINKA_SMB_TEST_DIR the
 * directory it serves as `music`, to the account, and as `public`, to guests.
 */
class SmbShare : public ::testing::Test {
protected:
  void SetUp() override {
    const char *address = std::getenv("KALINKA_SMB_TEST_SERVER");
    const char *served = std::getenv("KALINKA_SMB_TEST_DIR");
    if (!address || !served)
      GTEST_SKIP() << "scripts/test_smb.sh runs these";
    server = address;
    directory = served;
    std::mt19937 random(1);
    content.resize(3'500'001);
    for (auto &byte : content)
      byte = uint8_t(random());
    std::ofstream(directory + "/dir with ü%20.bin", std::ios::binary)
        .write(reinterpret_cast<const char *>(content.data()),
               std::streamsize(content.size()));
  }

  std::string uri(const std::string &share, const std::string &path) const {
    return "smb://" + server + "/" + share + "/" + path;
  }

  std::string server, directory;
  Bytes content;
  const SmbCredentials account{"kalinka", "kalinka-pass", ""};
};

TEST_F(SmbShare, ReadsAWholeFile) {
  SmbInputNode node(1, uri("music", "dir with ü%20.bin"), account);
  const auto read = drain(node);
  EXPECT_EQ(read.info.streamSize, content.size());
  EXPECT_EQ(read.pcm, content);
}

TEST_F(SmbShare, ReadsAsAGuest) {
  SmbInputNode node(1, uri("public", "dir with ü%20.bin"), {});
  EXPECT_EQ(drain(node).pcm, content);
}

TEST_F(SmbShare, SeeksInBothDirectionsAndPastTheEnd) {
  SmbInputNode node(1, uri("music", "dir with ü%20.bin"), account);
  ASSERT_GT(node.waitForDataFor({}, 5s, 1), 0u);
  for (const size_t target : {3'000'000, 17, 1'234'567, 0}) {
    ASSERT_EQ(node.seekTo(target), target);
    EXPECT_EQ(drain(node).pcm,
              Bytes(content.begin() + long(target), content.end()));
  }
  EXPECT_EQ(node.seekTo(content.size() + 9), content.size());
  EXPECT_TRUE(drain(node).pcm.empty());
}

TEST_F(SmbShare, HoldsNoMoreThanItsReadAhead) {
  constexpr size_t kReadAhead = 64 * 1024;
  SmbInputNode node(1, uri("music", "dir with ü%20.bin"), account, kReadAhead);
  EXPECT_EQ(node.waitForDataFor({}, 1s, content.size()), kReadAhead);
  EXPECT_EQ(drain(node).pcm, content);
}

TEST_F(SmbShare, KeepsUpWithDsd512OverASlowLink) {
  constexpr double kDsd512BytesPerSecond = 22'579'200 * 2 / 8;
  Bytes track;
  while (track.size() < 2 * kDsd512BytesPerSecond)
    track.insert(track.end(), content.begin(), content.end());
  std::ofstream(directory + "/long.bin", std::ios::binary)
      .write(reinterpret_cast<const char *>(track.data()),
             std::streamsize(track.size()));
  SlowLink link(server, 30ms);
  SmbInputNode node(1, "smb://" + link.address() + "/music/long.bin", account);
  ASSERT_GT(node.waitForDataFor({}, 5s, 1), 0u);

  const auto began = std::chrono::steady_clock::now();
  EXPECT_EQ(drain(node).pcm, track);
  const std::chrono::duration<double> took =
      std::chrono::steady_clock::now() - began;
  EXPECT_LT(took.count(), double(track.size()) / kDsd512BytesPerSecond);
}

TEST_F(SmbShare, BringsPiecesInTheOrderTheyWereAskedFor) {
  WakeSignal wake;
  SmbFile file(*parseSmbUri(uri("music", "dir with ü%20.bin")), account, wake,
               [] {});
  const auto last = content.size() - 5;
  for (const size_t offset : {size_t(1'000'000), size_t(0), last})
    file.ask(offset);
  EXPECT_EQ(file.asked(), 2 * SmbFile::kPieceBytes + 5);
  for (const size_t offset : {size_t(1'000'000), size_t(0), last}) {
    const auto piece = file.next();
    ASSERT_EQ(piece.size(), std::min(SmbFile::kPieceBytes, last + 5 - offset));
    EXPECT_TRUE(std::ranges::equal(
        piece, std::span(content).subspan(offset, piece.size())));
  }
  EXPECT_EQ(file.asked(), 0u);
}

TEST_F(SmbShare, ForgetsWhatWasAskedForEvenWhileWaitingForIt) {
  WakeSignal wake;
  std::unique_ptr<SmbFile> file;
  file = std::make_unique<SmbFile>(
      *parseSmbUri(uri("music", "dir with ü%20.bin")), account, wake, [&] {
        if (file)
          file->forget();
      });
  file->ask(0);
  file->ask(SmbFile::kPieceBytes);
  wake.raise();
  EXPECT_TRUE(file->next().empty());
  EXPECT_EQ(file->asked(), 0u);
  file->ask(7);
  EXPECT_TRUE(std::ranges::equal(
      file->next(), std::span(content).subspan(7, SmbFile::kPieceBytes)));
}

TEST_F(SmbShare, AWrongPasswordOrPathIsAnErrorThatKeepsThePassword) {
  const SmbCredentials wrong{"kalinka", "not-the-password", ""};
  SmbInputNode refused(1, uri("music", "dir with ü%20.bin"), wrong);
  SmbInputNode missing(1, uri("music", "missing.bin"), account);
  SmbInputNode folder(1, uri("music", "."), account);
  for (auto *node : {&refused, &missing, &folder}) {
    EXPECT_EQ(node->waitForDataFor({}, 10s, 1), 0u);
    const auto state = node->getState();
    ASSERT_EQ(state.state, AudioGraphNodeState::ERROR);
    EXPECT_FALSE(state.error->message.contains("password"));
  }
}

TEST_F(SmbShare, TranscodesATrack) {
  std::filesystem::copy_file(testFile("tone440.flac"), directory + "/tone.flac",
                             std::filesystem::copy_options::overwrite_existing);
  TranscodeRequest request;
  request.uri = uri("music", "tone.flac");
  request.format = FormatFlac;
  request.smb = account;
  EXPECT_EQ(decodeFlac(transcodeAll(request)).pcm,
            decodeFlac(testFile("tone440.flac")).pcm);
}
