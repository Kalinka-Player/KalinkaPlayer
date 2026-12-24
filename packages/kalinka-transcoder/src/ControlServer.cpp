#include "ControlServer.h"

#include "ControlLink.h"

#include <boost/beast/http.hpp>
#include <boost/beast/websocket.hpp>

#include <chrono>
#include <utility>

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace fs = std::filesystem;
namespace http = beast::http;
using local = asio::local::stream_protocol;

namespace {
constexpr auto kHandshakeTimeout = std::chrono::seconds(10);
constexpr size_t kMaxCores = 16;
constexpr std::string_view kPath = "/v1";

void makeDirectory(const fs::path &directory) {
  // Empty for a socket named without one, which is an error to create.
  if (!directory.empty() && fs::create_directories(directory))
    fs::permissions(directory, fs::perms::owner_all);
}

/// Removes the socket of a transcoder that is gone without having done so.
void removeAbandoned(asio::io_context &ioc, const fs::path &path) {
  if (!fs::is_socket(path))
    return;
  beast::error_code refused;
  local::socket(ioc).connect({path.string()}, refused);
  if (refused == asio::error::connection_refused)
    fs::remove(path);
}

local::acceptor listenAt(asio::io_context &ioc, const fs::path &path) {
  makeDirectory(path.parent_path());
  removeAbandoned(ioc, path);
  local::acceptor acceptor(ioc);
  acceptor.open();
  acceptor.bind({path.string()});
  // Before anyone can connect, which takes listen().
  fs::permissions(path, fs::perms::owner_read | fs::perms::owner_write);
  acceptor.listen();
  return acceptor;
}

void serveCore(ClientConnection<local> &client, TranscodeStore &store,
               uint16_t audioPort, std::stop_token stop) {
  const auto cut = client.cutOff(stop);
  beast::flat_buffer buffer;
  http::request<http::empty_body> request;
  client.stream().expires_after(kHandshakeTimeout);
  if (client.run([&](auto handler) {
        http::async_read(client.stream(), buffer, request, std::move(handler));
      }))
    return;
  client.stream().expires_never();
  if (request.target() == kPath && beast::websocket::is_upgrade(request))
    serveControl(client.context(), client.stream(), request, store, audioPort);
}
} // namespace

ControlServer::ControlServer(asio::io_context &ioc, TranscodeStore &store,
                             fs::path at, uint16_t audioPort)
    : path(std::move(at)),
      listener(ioc, listenAt(ioc, path), kMaxCores,
               [&store, audioPort](ClientConnection<local> &client,
                                   std::stop_token stop) {
                 serveCore(client, store, audioPort, stop);
               }) {}

ControlServer::~ControlServer() { stop(); }

void ControlServer::stop() {
  listener.stop();
  std::error_code ignored;
  if (!path.empty())
    fs::remove(std::exchange(path, {}), ignored);
}
