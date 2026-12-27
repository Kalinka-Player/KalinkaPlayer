#include "StreamServer.h"

#include "Transcode.h"
#include "Utils.h"

#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>
#include <spdlog/spdlog.h>

#include <charconv>
#include <poll.h>
#include <vector>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = beast::http;
using tcp = asio::ip::tcp;

namespace {
constexpr auto kRequestTimeout = std::chrono::seconds(10);
constexpr size_t kMaxConnections = 64;
constexpr size_t kWriteBytes = 16 * 1024;

/// A single satisfiable HTTP byte range, with an exclusive end.
struct ByteRange {
  uint64_t begin;
  uint64_t end;
};

std::optional<ByteRange> rangeOf(std::string_view value, uint64_t size) {
  if (!size || !value.starts_with("bytes="))
    return {};
  value.remove_prefix(6);
  const auto dash = value.find('-');
  if (dash == value.npos)
    return {};
  auto number = [](std::string_view digits, uint64_t &n) {
    auto end = digits.data() + digits.size();
    const auto parsed = std::from_chars(digits.data(), end, n);
    return parsed.ec == std::errc{} && parsed.ptr == end;
  };
  const auto tail = value.substr(dash + 1);
  uint64_t start, last;
  if (!dash) {
    if (!number(tail, last) || !last)
      return {};
    return ByteRange{size - std::min(size, last), size};
  }
  if (!number(value.substr(0, dash), start) || start >= size)
    return {};
  if (tail.empty())
    return ByteRange{start, size};
  if (!number(tail, last) || last < start)
    return {};
  return ByteRange{start, std::min(size - 1, last) + 1};
}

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
    const std::string_view target = request.target();
    const auto path = target.substr(0, target.find('?'));
    const auto transcode =
        path.starts_with(StreamServer::kStreamPath)
            ? store.find(path.substr(StreamServer::kStreamPath.size()))
            : nullptr;
    if (!transcode ||
        (path.size() != target.size() &&
         target.substr(path.size()) !=
             "?epoch=" + std::to_string(transcode->request.generation)))
      return refuse(request, stop, http::status::not_found, "No such stream\n");
    auto either = combineStopTokens(stop, transcode->ended());
    respond(request, *transcode, either.get_token());
    if (transcode->ended().stop_requested())
      store.close(std::string(path.substr(StreamServer::kStreamPath.size())),
                  transcode);
  }

private:
  using Request = http::request<http::empty_body>;

  ClientConnection<tcp> &client;
  TranscodeStore &store;

  void respond(const Request &request, OpenTranscode &transcode,
               std::stop_token stop) {
    if (transcode.request.passthrough)
      return serveFile(request, transcode, stop);
    const auto cut = client.cutOff(stop);
    auto header = headerFor(request, http::status::ok,
                            mediaTypeOf(transcode.request.output.codec));
    header.set(http::field::accept_ranges, "none");
    if (transcode.request.generation)
      header.set("X-Kalinka-Music", "1");
    const bool chunked = request.version() >= 11;
    header.chunked(chunked);
    if (request.method() == http::verb::head) {
      sendHeader(header);
      return;
    }

    const auto requested = std::chrono::steady_clock::now();
    bool firstBlock = true;
    bool begun = false;
    try {
      const auto run = transcode.run(stop);
      if (!run) {
        if (transcode.request.generation)
          return refuse(request, stop, http::status::conflict,
                        "Reader already claimed\n");
        return refuse(request, stop, http::status::service_unavailable,
                      "Too many streams are running\n");
      }
      const Playback::ReaderPresent present = [this] {
        pollfd peer{client.stream().socket().native_handle(), POLLRDHUP, 0};
        return ::poll(&peer, 1, 0) <= 0;
      };
      if (transcode.request.generation) {
        if (const auto frames = run->transcode.description().historyFrames)
          header.set("X-Kalinka-History-Frames", std::to_string(frames));
        client.stream().expires_after(std::chrono::seconds(60));
        begun = true;
        if (!sendHeader(header)) {
          if (!stop.stop_requested())
            transcode.failed("The audio reader disconnected");
          return;
        }
      }
      std::vector<uint8_t> bytes;
      for (bool more = true; more;) {
        bytes.clear();
        while (more &&
               bytes.size() < (transcode.request.generation ? 1 : kWriteBytes))
          more = run->transcode.next(bytes, stop, present);
        client.stream().expires_after(std::chrono::seconds(60));
        if ((!std::exchange(begun, true) && !sendHeader(header)) ||
            (!bytes.empty() && !send(bytes, chunked))) {
          if (!stop.stop_requested())
            transcode.failed("The audio reader disconnected");
          return;
        }
        if (firstBlock && !bytes.empty()) {
          firstBlock = false;
          const auto elapsed = std::chrono::steady_clock::now() - requested;
          spdlog::info("First audio block sent in {} ms, generation {}",
                       std::chrono::duration_cast<std::chrono::milliseconds>(elapsed).count(),
                       transcode.request.generation);
        }
      }
      if (chunked)
        client.run([&](auto handler) {
          asio::async_write(client.stream(), http::make_chunk_last(),
                            std::move(handler));
        });
    } catch (const Transcode::Cancelled &) {
    } catch (const std::exception &) {
      spdlog::warn("Transcode failed");
      transcode.failed("Audio transfer failed");
      // Once begun, the missing last chunk is what tells the client.
      if (!begun)
        refuse(request, stop, http::status::bad_gateway,
               "The source could not be read\n");
    }
  }

  void serveFile(const Request &request, OpenTranscode &transcode,
                 std::stop_token stop) {
    const auto cut = client.cutOff(stop);
    const auto requested = std::chrono::steady_clock::now();
    bool firstBlock = true;
    bool begun = false;
    try {
      const bool reading = request.method() == http::verb::get;
      auto &file = transcode.relay(stop, reading);
      const auto size = file.size();
      auto header = headerFor(request, http::status::ok,
                              transcode.request.passthrough->c_str());
      header.set(http::field::accept_ranges, "bytes");
      header.set(http::field::access_control_expose_headers,
                 "Content-Range, Accept-Ranges");
      ByteRange span{0, size};
      if (reading && request.count(http::field::range)) {
        const auto range = rangeOf(request[http::field::range], size);
        if (!range || request.count(http::field::range) != 1) {
          header.result(http::status::range_not_satisfiable);
          header.set(http::field::content_range,
                     "bytes */" + std::to_string(size));
          header.content_length(0);
          sendHeader(header);
          return;
        }
        span = *range;
        header.result(http::status::partial_content);
        header.set(http::field::content_range,
                   "bytes " + std::to_string(span.begin) + "-" +
                       std::to_string(span.end - 1) + "/" +
                       std::to_string(size));
      }
      header.content_length(span.end - span.begin);
      std::vector<uint8_t> bytes;
      do {
        if (reading && span.begin < span.end)
          file.read(span.begin, span.end, bytes, stop);
        client.stream().expires_after(std::chrono::seconds(60));
        if ((!std::exchange(begun, true) && !sendHeader(header)) ||
            (!bytes.empty() && !send(bytes, false)))
          return;
        span.begin += bytes.size();
      } while (reading && span.begin < span.end && !stop.stop_requested());
    } catch (const Transcode::Cancelled &) {
    } catch (const std::exception &) {
      if (!begun && !stop.stop_requested())
        refuse(request, stop, http::status::bad_gateway, "SMB read failed\n");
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
