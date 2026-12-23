#pragma once

#include "TranscodeStore.h"

#include <boost/asio.hpp>

#include <atomic>
#include <cstdint>
#include <list>
#include <memory>
#include <string>
#include <string_view>

/**
 * @brief Hands the open transcodes out over HTTP.
 *
 * Every connection has a thread of its own, and every GET of a stream runs its
 * own Transcode there, so none waits for or disturbs another. A connection
 * answers one request and closes.
 * @note Its own calls belong to the io_context's thread. It must outlive that
 * io_context's last run.
 */
class StreamServer {
public:
  /// Before a stream's id in its path.
  static constexpr std::string_view kStreamPath = "/stream/";

  /**
   * @param port Listened on at 127.0.0.1 only; 0 takes any that is free.
   * @param maxStreams How many run at once; one more is answered 503.
   * @throws boost::system::system_error when the port cannot be had.
   */
  StreamServer(boost::asio::io_context &ioc, const TranscodeStore &store,
               uint16_t port, unsigned maxStreams);
  ~StreamServer();

  uint16_t port() const;
  /// Ends every stream and stops listening.
  void stop();

private:
  class Connection;

  boost::asio::io_context &ioc;
  const TranscodeStore &store;
  const unsigned maxStreams;
  std::atomic<unsigned> streams{0};
  boost::asio::ip::tcp::acceptor acceptor;
  boost::asio::steady_timer acceptRetry;
  std::list<std::unique_ptr<Connection>> connections;

  void accept();
};
