#include <gtest/gtest.h>

#include <boost/asio.hpp>
#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>
#include <boost/beast/websocket.hpp>

#include <chrono>
#include <functional>
#include <memory>
#include <string>
#include <vector>

#include "net/WsTransport.h"

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
namespace websocket = beast::websocket;
using tcp = asio::ip::tcp;
using namespace std::chrono_literals;

namespace {

/// A WebSocket server on a loopback port: accepts, reads, can talk back and
/// hang up. Everything runs on the test's io_context.
class LoopbackServer {
public:
  explicit LoopbackServer(asio::io_context &ioc)
      : ioc_(ioc), acceptor_(ioc, {asio::ip::address_v4::loopback(), 0}) {
    accept();
  }

  uint16_t port() const { return acceptor_.local_endpoint().port(); }
  int accepted = 0;
  std::vector<std::string> received;
  std::string path;

  void send(const std::string &data) {
    session_->ws.binary(true);
    session_->ws.async_write(asio::buffer(data),
                             [](beast::error_code, std::size_t) {});
  }

  void drop() {
    beast::error_code ec;
    session_->ws.next_layer().close(ec);
  }

  bool open() const { return session_ && session_->ws.is_open(); }

private:
  struct PeerSession {
    explicit PeerSession(asio::io_context &ioc) : ws(tcp::socket(ioc)) {}
    websocket::stream<tcp::socket> ws;
    beast::flat_buffer buffer;
    http::request<http::string_body> upgrade;
  };

  void accept() {
    acceptor_.async_accept([this](beast::error_code ec, tcp::socket socket) {
      if (ec) {
        return;
      }
      session_ = std::make_shared<PeerSession>(ioc_);
      session_->ws.next_layer() = std::move(socket);
      auto held = session_;
      http::async_read(
          held->ws.next_layer(), held->buffer, held->upgrade,
          [this, held](beast::error_code ec, std::size_t) {
            if (ec) {
              return;
            }
            path = held->upgrade.target();
            held->ws.async_accept(held->upgrade,
                                  [this, held](beast::error_code ec) {
                                    if (!ec) {
                                      ++accepted;
                                      read(held);
                                    }
                                  });
          });
      accept();  // the transport reconnects; keep accepting
    });
  }

  void read(std::shared_ptr<PeerSession> session) {
    session->ws.async_read(
        session->buffer, [this, session](beast::error_code ec, std::size_t) {
          if (ec) {
            return;
          }
          received.push_back(beast::buffers_to_string(session->buffer.data()));
          session->buffer.consume(session->buffer.size());
          read(session);
        });
  }

  asio::io_context &ioc_;
  tcp::acceptor acceptor_;
  std::shared_ptr<PeerSession> session_;
};

}  // namespace

class WsTransportTest : public ::testing::Test {
protected:
  std::shared_ptr<WsTransport>
  makeTransport(const std::string &path = WsTransport::kRendererPath) {
    auto transport = std::make_shared<WsTransport>(
        ioc,
        CoreEndpoint{"loopback", "127.0.0.1", server.port(), "loopback"},
        10ms, path);
    transport->bind({
        [this] { ++ups; },
        [this](const std::string &data) { messages.push_back(data); },
        [this] { ++downs; },
    });
    return transport;
  }

  /// Drive the io_context until @p done or the deadline; false on timeout.
  bool runUntil(const std::function<bool()> &done,
                std::chrono::milliseconds budget = 2s) {
    const auto deadline = std::chrono::steady_clock::now() + budget;
    while (!done() && std::chrono::steady_clock::now() < deadline) {
      ioc.run_one_for(50ms);
    }
    return done();
  }

  asio::io_context ioc;
  LoopbackServer server{ioc};
  int ups = 0;
  int downs = 0;
  std::vector<std::string> messages;
};

TEST_F(WsTransportTest, MessagesFlowBothWaysOnceUp) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  EXPECT_TRUE(transport->send("from-renderer"));
  ASSERT_TRUE(runUntil([&] { return !server.received.empty(); }));
  EXPECT_EQ(server.received[0], "from-renderer");

  server.send("from-core");
  ASSERT_TRUE(runUntil([&] { return !messages.empty(); }));
  EXPECT_EQ(messages[0], "from-core");

  transport->stop({});
}

TEST_F(WsTransportTest, RegistersAtThePathItIsGiven) {
  for (const std::string path : {"/renderer/ws", "/transcoder/ws"}) {
    const int before = ups;
    auto transport = makeTransport(path);
    transport->start();
    ASSERT_TRUE(runUntil([&] { return ups > before; }));
    EXPECT_EQ(server.path, path);
    transport->stop({});
  }
}

TEST_F(WsTransportTest, SendIsRefusedWhileDown) {
  auto transport = makeTransport();
  EXPECT_FALSE(transport->send("too early"));
  transport->stop({});
}

TEST_F(WsTransportTest, ADropReportsDownAndReconnects) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  server.drop();

  ASSERT_TRUE(runUntil([&] { return downs == 1; }));
  ASSERT_TRUE(runUntil([&] { return ups == 2; }));  // 10ms retry
  transport->stop({});
}

TEST_F(WsTransportTest, ASupersededConnectionsCancelledReadIsNotAFailure) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  // What a retry firing against a healthy link does: connect() replaces the
  // stream while its read is still pending. The cancelled read must not count
  // as a loss of the new connection — that way lies a reconnect loop killing
  // every connection it makes, once per retry delay.
  transport->start();

  ASSERT_TRUE(runUntil([&] { return ups == 2; }));
  ioc.run_for(200ms);  // many 10ms retry periods
  EXPECT_EQ(ups, 2);
  EXPECT_EQ(downs, 1);
  transport->stop({});
}

TEST_F(WsTransportTest, GiveUpWithARetryPendingStaysGivenUp) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  server.drop();
  ASSERT_TRUE(runUntil([&] { return downs == 1; }));  // retry now scheduled

  transport->giveUp();

  ioc.run_for(200ms);
  EXPECT_EQ(ups, 1);  // the pending retry must not resurrect the link
}

TEST_F(WsTransportTest, GiveUpReportsDownAndStaysDown) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  transport->giveUp();

  EXPECT_EQ(downs, 1);
  // With a 10ms retry a reconnect would land well inside this window.
  ioc.run_for(200ms);
  EXPECT_EQ(ups, 1);
}

TEST_F(WsTransportTest, StopFlushesTheFinalFrame) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  transport->stop("goodbye");

  ASSERT_TRUE(runUntil([&] { return !server.received.empty(); }));
  EXPECT_EQ(server.received[0], "goodbye");
  EXPECT_EQ(downs, 1);
  ioc.run_for(100ms);
  EXPECT_EQ(ups, 1);  // stopped means stopped
}

TEST_F(WsTransportTest, StopWithoutAFinalFrameSendsNoShutdownMessage) {
  auto transport = makeTransport();
  transport->start();
  ASSERT_TRUE(runUntil([&] { return ups == 1; }));

  // Endpoint replacement deliberately looks like a dropped route to the Core:
  // it must preserve a playback session for the replacement link to reclaim.
  transport->stop({});

  EXPECT_EQ(downs, 1);
  ioc.run_for(100ms);
  EXPECT_TRUE(server.received.empty());
  EXPECT_EQ(ups, 1);
}
