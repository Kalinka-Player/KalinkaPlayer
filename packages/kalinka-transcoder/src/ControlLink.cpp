#include "ControlLink.h"

#include "ControlSession.h"

#include <boost/beast/websocket.hpp>
#include <spdlog/spdlog.h>

#include <deque>
#include <memory>
#include <mutex>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
namespace websocket = beast::websocket;

namespace {
constexpr size_t kMaxMessage = 64 * 1024;

/// The WebSocket, and what waits to be written to it.
class ControlLink : public std::enable_shared_from_this<ControlLink> {
public:
  ControlLink(asio::io_context &own, beast::tcp_stream &stream)
      : own(own), socket(stream) {
    socket.set_option(
        websocket::stream_base::timeout::suggested(beast::role_type::server));
    socket.read_message_max(kMaxMessage);
    socket.binary(true);
  }

  void start(const http::request<http::empty_body> &upgrade,
             ControlSession &session) {
    socket.async_accept(upgrade, [this, &session](beast::error_code error) {
      if (error)
        return own.stop();
      spdlog::info("A Core is connected");
      read(session);
    });
  }

  /// From any thread; nothing happens once closed.
  void send(std::string message) {
    std::lock_guard lock(mutex);
    if (closed)
      return;
    asio::post(socket.get_executor(), [self = shared_from_this(),
                                       message = std::move(message)]() mutable {
      self->waiting.push_back(std::move(message));
      if (self->waiting.size() == 1)
        self->write();
    });
  }

  void close() {
    std::lock_guard lock(mutex);
    closed = true;
  }

private:
  asio::io_context &own;
  websocket::stream<beast::tcp_stream &> socket;
  beast::flat_buffer buffer;
  std::deque<std::string> waiting; ///< The first is being written.
  std::mutex mutex;
  bool closed = false;

  void read(ControlSession &session) {
    socket.async_read(
        buffer, [this, &session](beast::error_code error, size_t) {
          // Not left to run dry: the idle timer would keep it going for
          // minutes.
          if (error)
            return own.stop();
          session.onMessage(beast::buffers_to_string(buffer.data()));
          buffer.clear();
          read(session);
        });
  }

  void write() {
    socket.async_write(
        asio::buffer(waiting.front()),
        [self = shared_from_this()](beast::error_code error, size_t) {
          self->waiting.pop_front();
          if (error)
            self->waiting.clear();
          else if (!self->waiting.empty())
            self->write();
        });
  }
};
} // namespace

void serveControl(asio::io_context &own, beast::tcp_stream &stream,
                  const http::request<http::empty_body> &upgrade,
                  TranscodeStore &store) {
  const auto link = std::make_shared<ControlLink>(own, stream);
  {
    ControlSession session(
        store, [link](std::string message) { link->send(std::move(message)); });
    link->start(upgrade, session);
    own.restart();
    own.run();
  }
  link->close();
  // What was still being sent is let go while the socket it names exists.
  beast::error_code ignored;
  stream.socket().close(ignored);
  own.restart();
  own.poll();
  spdlog::info("The Core is gone");
}
