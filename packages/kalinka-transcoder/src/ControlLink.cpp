#include "ControlLink.h"

#include "ControlSession.h"

#include <boost/beast/websocket.hpp>
#include <spdlog/spdlog.h>

#include <deque>
#include <functional>
#include <memory>
#include <mutex>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
namespace websocket = beast::websocket;

namespace {
constexpr size_t kMaxMessage = 64 * 1024;

using Stream = beast::basic_stream<asio::local::stream_protocol>;

/**
 * @brief Where a stream leaves what it has to tell the Core. Thread-safe.
 *
 * A reader may still hold one after the Core is gone, so it owns nothing of
 * the connection.
 */
class Outbox {
public:
  using Deliver = std::function<void(std::string message)>;

  explicit Outbox(Deliver deliver) : deliver(std::move(deliver)) {}

  /// Nothing happens once closed.
  void send(std::string message) {
    std::lock_guard lock(mutex);
    if (deliver)
      deliver(std::move(message));
  }

  /// Nothing is being delivered, or will be, once this returns.
  void close() {
    std::lock_guard lock(mutex);
    deliver = nullptr;
  }

private:
  std::mutex mutex;
  Deliver deliver;
};

/// The WebSocket, and what waits to be written to it.
class ControlLink {
public:
  ControlLink(asio::io_context &own, Stream &stream)
      : own(own), socket(stream) {
    socket.set_option(
        websocket::stream_base::timeout::suggested(beast::role_type::server));
    socket.read_message_max(kMaxMessage);
    socket.binary(true);
  }

  ~ControlLink() { outbox->close(); }

  /// Takes messages for the Core until this goes.
  std::shared_ptr<Outbox> sender() const { return outbox; }

  void start(const http::request<http::empty_body> &upgrade,
             ControlSession &session, uint16_t audioPort) {
    socket.async_accept(upgrade,
                        [this, &session, audioPort](beast::error_code error) {
                          if (error)
                            return own.stop();
                          spdlog::info("A Core is connected");
                          session.greet(audioPort);
                          read(session);
                        });
  }

private:
  asio::io_context &own;
  websocket::stream<Stream &> socket;
  beast::flat_buffer buffer;
  std::deque<std::string> waiting; ///< The first is being written.
  const std::shared_ptr<Outbox> outbox = std::make_shared<Outbox>(
      [this](std::string message) { send(std::move(message)); });

  /// From any thread.
  void send(std::string message) {
    asio::post(own, [this, message = std::move(message)]() mutable {
      waiting.push_back(std::move(message));
      if (waiting.size() == 1)
        write();
    });
  }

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
    socket.async_write(asio::buffer(waiting.front()),
                       [this](beast::error_code error, size_t) {
                         waiting.pop_front();
                         if (error)
                           waiting.clear();
                         else if (!waiting.empty())
                           write();
                       });
  }
};
} // namespace

void serveControl(asio::io_context &own, Stream &stream,
                  const http::request<http::empty_body> &upgrade,
                  TranscodeStore &store, uint16_t audioPort) {
  ControlLink link(own, stream);
  {
    ControlSession session(store,
                           [outbox = link.sender()](std::string message) {
                             outbox->send(std::move(message));
                           });
    link.start(upgrade, session, audioPort);
    own.restart();
    own.run();
  }
  // What was still being sent is let go while the socket it names exists.
  beast::error_code ignored;
  stream.socket().close(ignored);
  own.restart();
  own.poll();
  spdlog::info("The Core is gone");
}
