#pragma once

#include "ConnectionListener.h"
#include "TranscodeStore.h"

#include <boost/asio.hpp>

#include <cstdint>
#include <string_view>

/**
 * @brief Serves the open streams over HTTP, on every address of the machine:
 * whoever knows a stream's id can read it, and there is nothing else here.
 *
 * A playback generation has one reader. Independent jobs allow fresh reads.
 * A connection answers one request and closes.
 * @note Its own calls belong to the io_context's thread. It must outlive that
 * io_context's last run.
 */
class StreamServer {
public:
  /// Before a stream's id in its path.
  static constexpr std::string_view kStreamPath = "/stream/";

  /**
   * @param port 0 takes any that is free.
   * @param store Outlives the server.
   * @throws boost::system::system_error when the port cannot be had.
   */
  StreamServer(boost::asio::io_context &ioc, TranscodeStore &store,
               uint16_t port);

  uint16_t port() const { return listener.endpoint().port(); }
  /// Cuts off every reader and stops listening.
  void stop() { listener.stop(); }

private:
  ConnectionListener<boost::asio::ip::tcp> listener;
};
