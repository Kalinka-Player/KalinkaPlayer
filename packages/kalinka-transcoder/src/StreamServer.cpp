#include "StreamServer.h"

#include "Transcode.h"
#include "Utils.h"

#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>
#include <spdlog/spdlog.h>

#include <vector>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;

namespace {
constexpr auto kRequestTimeout = std::chrono::seconds(10);
constexpr size_t kMaxConnections = 64;
constexpr size_t kWriteBytes = 16 * 1024;

/// One request and its answer.
class Exchange {
public:
  Exchange(ClientConnection<tcp> &client, TranscodeStore &store)
      : client(client), store(store) {}

  void serve(std::stop_token stop) {
    auto &socket = client.stream().socket();
    beast::error_code ignored;
    socket.set_option(asio::socket_base::keep_alive(true), ignored);
    socket.set_option(tcp::no_delay(true), ignored);
    Request request;
    {
      const auto cut = client.cutOff(stop);
      beast::flat_buffer buffer;
      client.stream().expires_after(kRequestTimeout);
      if (client.run([&](auto handler) {
            http::async_read(client.stream(), buffer, request,
                             std::move(handler));
          }))
        return;
      client.stream().expires_never();
    }
    if (request.method() != http::verb::get &&
        request.method() != http::verb::head)
      return refuse(request, stop, http::status::method_not_allowed,
                    "Only GET and HEAD are answered\n");
    std::string_view path = request.target();
    path = path.substr(0, path.find('?'));
    const auto transcode =
        path.starts_with(StreamServer::kStreamPath)
            ? store.find(path.substr(StreamServer::kStreamPath.size()))
            : nullptr;
    if (!transcode)
      return refuse(request, stop, http::status::not_found, "No such stream\n");
    auto either = combineStopTokens(stop, transcode->ended());
    respond(request, *transcode, either.get_token());
  }

private:
  using Request = http::request<http::empty_body>;

  ClientConnection<tcp> &client;
  TranscodeStore &store;

  void respond(const Request &request, OpenTranscode &transcode,
               std::stop_token stop) {
    const auto cut = client.cutOff(stop);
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
        client.run([&](auto handler) {
          asio::async_write(client.stream(), http::make_chunk_last(),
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
    // A browser player's page comes from the Core's port, not this one.
    header.set(http::field::access_control_allow_origin, "*");
    header.keep_alive(false);
    return header;
  }

  bool sendHeader(http::response<http::empty_body> &header) {
    http::response_serializer<http::empty_body> serializer{header};
    return !client.run([&](auto handler) {
      http::async_write_header(client.stream(), serializer, std::move(handler));
    });
  }

  bool send(const std::vector<uint8_t> &bytes, bool chunked) {
    return !client.run([&](auto handler) {
      if (chunked)
        asio::async_write(client.stream(),
                          http::make_chunk(asio::buffer(bytes)),
                          std::move(handler));
      else
        asio::async_write(client.stream(), asio::buffer(bytes),
                          std::move(handler));
    });
  }

  void refuse(const Request &request, std::stop_token stop, http::status status,
              const char *reason) {
    const auto cut = client.cutOff(stop);
    http::response<http::string_body> response{
        headerFor(request, status, "text/plain").base(), reason};
    if (status == http::status::method_not_allowed)
      response.set(http::field::allow, "GET, HEAD");
    response.prepare_payload();
    http::response_serializer<http::string_body> serializer{response};
    client.run([&](auto handler) {
      if (request.method() == http::verb::head)
        http::async_write_header(client.stream(), serializer,
                                 std::move(handler));
      else
        http::async_write(client.stream(), serializer, std::move(handler));
    });
  }
};

tcp::acceptor listenEverywhere(asio::io_context &ioc, uint16_t port) {
  // With the system's default, an IPv6 socket may leave IPv4 out.
  tcp::acceptor acceptor(ioc);
  beast::error_code error;
  acceptor.open(tcp::v6(), error);
  if (error)
    return tcp::acceptor(ioc, tcp::endpoint(tcp::v4(), port));
  acceptor.set_option(asio::socket_base::reuse_address(true));
  acceptor.set_option(asio::ip::v6_only(false));
  acceptor.bind({tcp::v6(), port});
  acceptor.listen();
  return acceptor;
}
} // namespace

StreamServer::StreamServer(asio::io_context &ioc, TranscodeStore &store,
                           uint16_t port)
    : listener(ioc, listenEverywhere(ioc, port), kMaxConnections,
               [&store](ClientConnection<tcp> &client, std::stop_token stop) {
                 Exchange(client, store).serve(stop);
               }) {}
