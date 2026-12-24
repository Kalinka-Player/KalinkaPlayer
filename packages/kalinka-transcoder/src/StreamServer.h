#pragma once

#include "TranscodeStore.h"

#include <boost/asio.hpp>

#include <cstdint>
#include <list>
#include <memory>
#include <string>
#include <string_view>

/**
 * @brief The transcoder's one port: Cores connect to it, and the streams they
 * open are read from it.
 *
 * Every connection has a thread of its own, and every GET of a stream runs its
 * own Transcode there, so none waits for or disturbs another. A connection
 * answers one request, or stays a Core's, and closes.
 * @note Its own calls belong to the io_context's thread. It must outlive that
 * io_context's last run.
 */
class StreamServer {
public:
  /// Before a stream's id in its path.
  static constexpr std::string_view kStreamPath = "/stream/";
  /// Where a Core connects.
  static constexpr std::string_view kControlPath = "/v1";

  /**
   * @param port Listened on at 127.0.0.1 only; 0 takes any that is free.
   * @param store Outlives the server.
   * @throws boost::system::system_error when the port cannot be had.
   */
  StreamServer(boost::asio::io_context &ioc, TranscodeStore &store,
               uint16_t port);
  ~StreamServer();

  uint16_t port() const;
  /// Ends every stream and stops listening.
  void stop();

private:
  class Connection;

  boost::asio::io_context &ioc;
  TranscodeStore &store;
  boost::asio::ip::tcp::acceptor acceptor;
  boost::asio::steady_timer acceptRetry;
  std::list<std::unique_ptr<Connection>> connections;

  void accept();
  /// After a pause, for what is short to be given back.
  void acceptLater();
  /// Serves @p incoming, or hangs up on it when there is no room or thread.
  void take(std::unique_ptr<Connection> incoming);
};
