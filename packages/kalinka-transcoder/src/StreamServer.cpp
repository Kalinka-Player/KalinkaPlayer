#include "StreamServer.h"

#include "ControlLink.h"
#include "Transcode.h"
#include "Utils.h"

#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>
#include <boost/beast/websocket.hpp>
#include <spdlog/spdlog.h>

#include <optional>
#include <system_error>
#include <thread>
#include <vector>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;

namespace {
constexpr auto kRequestTimeout = std::chrono::seconds(10);
constexpr auto kAcceptRetryDelay = std::chrono::milliseconds(200);
constexpr size_t kMaxConnections = 64;
constexpr size_t kWriteBytes = 16 * 1024;
} // namespace

/// One client, on a thread and an io_context of its own.
class StreamServer::Connection {
public:
  explicit Connection(StreamServer &server) : server(server) {}

  tcp::socket &socket() { return stream.socket(); }

  /// @param done Called on the connection's thread as its last act.
  void start(std::function<void()> done) {
    thread = std::jthread([this, done = std::move(done)](std::stop_token stop) {
      try {
        serve(stop);
      } catch (const std::exception &error) {
        spdlog::warn("Stream connection failed: {}", error.what());
      }
      beast::error_code ignored;
      socket().shutdown(tcp::socket::shutdown_send, ignored);
      socket().close(ignored);
      done();
    });
  }

private:
  using Request = http::request<http::empty_body>;

  StreamServer &server;
  asio::io_context own;
  beast::tcp_stream stream{own};
  std::jthread thread; ///< Last, so it ends before what it uses goes.

  /// Starts an asynchronous operation with @p begin and waits for it, so that
  /// it can time out and be cut off, which a blocking one cannot.
  template <typename Begin> beast::error_code run(Begin &&begin) {
    beast::error_code result;
    begin([&result](beast::error_code error, size_t) { result = error; });
    own.restart();
    own.run();
    return result;
  }

  void serve(std::stop_token stop) {
    beast::error_code ignored;
    socket().set_option(asio::socket_base::keep_alive(true), ignored);
    socket().set_option(tcp::no_delay(true), ignored);
    Request request;
    {
      const auto cut = cutOff(stop);
      beast::flat_buffer buffer;
      stream.expires_after(kRequestTimeout);
      if (run([&](auto handler) {
            http::async_read(stream, buffer, request, std::move(handler));
          }))
        return;
      stream.expires_never();
    }
    if (request.target() == kControlPath)
      return control(request, stop);
    if (request.method() != http::verb::get &&
        request.method() != http::verb::head)
      return refuse(request, stop, http::status::method_not_allowed,
                    "Only GET and HEAD are answered\n");
    std::string_view path = request.target();
    path = path.substr(0, path.find('?'));
    const auto transcode =
        path.starts_with(kStreamPath)
            ? server.store.find(path.substr(kStreamPath.size()))
            : nullptr;
    if (!transcode)
      return refuse(request, stop, http::status::not_found, "No such stream\n");
    auto either = combineStopTokens(stop, transcode->ended());
    respond(request, *transcode, either.get_token());
  }

  void control(const Request &request, std::stop_token stop) {
    if (!beast::websocket::is_upgrade(request))
      return refuse(request, stop, http::status::upgrade_required,
                    "A WebSocket is expected here\n");
    // Only a browser names one, and no web page may have files read out to it.
    if (request.count(http::field::origin))
      return refuse(request, stop, http::status::forbidden,
                    "Not for web pages\n");
    const auto cut = cutOff(stop);
    serveControl(own, stream, request, server.store);
  }

  /// Closes the socket under whatever waits on it once @p stop is requested.
  std::unique_ptr<std::stop_callback<std::function<void()>>>
  cutOff(std::stop_token stop) {
    return std::make_unique<std::stop_callback<std::function<void()>>>(
        stop, [this] {
          asio::post(own, [this] {
            beast::error_code ignored;
            socket().close(ignored);
          });
        });
  }

  void respond(const Request &request, OpenTranscode &transcode,
               std::stop_token stop) {
    const auto cut = cutOff(stop);
    auto header = headerFor(request, http::status::ok,
                            mediaTypeOf(transcode.request.output.codec));
    header.set(http::field::accept_ranges, "none");
    const bool chunked = request.version() >= 11;
    header.chunked(chunked);
    if (request.method() == http::verb::head) {
      sendHeader(header);
      return;
    }

    bool begun = false;
    try {
      const auto run = transcode.run(stop);
      if (!run)
        return refuse(request, stop, http::status::service_unavailable,
                      "Too many streams are running\n");
      std::vector<uint8_t> bytes;
      for (bool more = true; more;) {
        bytes.clear();
        while (more && bytes.size() < kWriteBytes)
          more = run->transcode.next(bytes, stop);
        if (!std::exchange(begun, true) && !sendHeader(header))
          return;
        if (!bytes.empty() && !send(bytes, chunked))
          return;
      }
      if (chunked)
        this->run([&](auto handler) {
          asio::async_write(stream, http::make_chunk_last(),
                            std::move(handler));
        });
    } catch (const Transcode::Cancelled &) {
    } catch (const std::exception &error) {
      spdlog::warn("Transcode failed: {}", error.what());
      transcode.failed(error.what());
      // Once begun, the missing last chunk is what tells the client.
      if (!begun)
        refuse(request, stop, http::status::bad_gateway,
               "The source could not be read\n");
    }
  }

  static http::response<http::empty_body> headerFor(const Request &request,
                                                    http::status status,
                                                    const char *contentType) {
    http::response<http::empty_body> header{status, request.version()};
    header.set(http::field::content_type, contentType);
    header.set(http::field::cache_control, "no-store");
    header.keep_alive(false);
    return header;
  }

  bool sendHeader(http::response<http::empty_body> &header) {
    http::response_serializer<http::empty_body> serializer{header};
    return !run([&](auto handler) {
      http::async_write_header(stream, serializer, std::move(handler));
    });
  }

  bool send(const std::vector<uint8_t> &bytes, bool chunked) {
    return !run([&](auto handler) {
      if (chunked)
        asio::async_write(stream, http::make_chunk(asio::buffer(bytes)),
                          std::move(handler));
      else
        asio::async_write(stream, asio::buffer(bytes), std::move(handler));
    });
  }

  void refuse(const Request &request, std::stop_token stop, http::status status,
              const char *reason) {
    const auto cut = cutOff(stop);
    http::response<http::string_body> response{
        headerFor(request, status, "text/plain").base(), reason};
    if (status == http::status::method_not_allowed)
      response.set(http::field::allow, "GET, HEAD");
    response.prepare_payload();
    http::response_serializer<http::string_body> serializer{response};
    run([&](auto handler) {
      if (request.method() == http::verb::head)
        http::async_write_header(stream, serializer, std::move(handler));
      else
        http::async_write(stream, serializer, std::move(handler));
    });
  }
};

StreamServer::StreamServer(asio::io_context &ioc, TranscodeStore &store,
                           uint16_t port)
    : ioc(ioc), store(store),
      acceptor(ioc, {asio::ip::address_v4::loopback(), port}),
      acceptRetry(ioc) {
  accept();
}

StreamServer::~StreamServer() { stop(); }

uint16_t StreamServer::port() const { return acceptor.local_endpoint().port(); }

void StreamServer::stop() {
  beast::error_code ignored;
  acceptor.close(ignored);
  acceptRetry.cancel();
  connections.clear();
}

void StreamServer::acceptLater() {
  acceptRetry.expires_after(kAcceptRetryDelay);
  acceptRetry.async_wait([this](beast::error_code error) {
    // Cancelling comes too late for a wait that is already over.
    if (!error && acceptor.is_open())
      accept();
  });
}

void StreamServer::take(std::unique_ptr<Connection> incoming) {
  if (connections.size() >= kMaxConnections)
    return;
  const auto at = connections.insert(connections.end(), std::move(incoming));
  try {
    (*at)->start([this, at] {
      asio::post(ioc, [this, at] {
        if (acceptor.is_open())
          connections.erase(at);
      });
    });
  } catch (const std::system_error &error) {
    spdlog::warn("Turning a connection away: {}", error.what());
    connections.erase(at);
  }
}

void StreamServer::accept() {
  auto incoming = std::make_shared<std::unique_ptr<Connection>>();
  try {
    *incoming = std::make_unique<Connection>(*this);
  } catch (const std::exception &error) {
    spdlog::warn("Cannot take a connection yet: {}", error.what());
    return acceptLater();
  }
  acceptor.async_accept((*incoming)->socket(),
                        [this, incoming](beast::error_code error) {
                          if (!acceptor.is_open())
                            return;
                          // Out of descriptors, most likely: at once, it would
                          // only spin.
                          if (error)
                            return acceptLater();
                          take(std::move(*incoming));
                          accept();
                        });
}
