#pragma once

#include "ConnectionListener.h"
#include "TranscodeStore.h"

#include <boost/asio.hpp>

#include <cstdint>
#include <filesystem>

/**
 * @brief Where Cores connect to have tracks opened: a Unix socket for this
 * user alone, since passwords of shares are sent over it and files are read
 * for whoever is connected.
 * @note Its calls belong to the io_context's thread. It must outlive that
 * io_context's last run.
 */
class ControlServer {
public:
  /**
   * @param path Of the socket. A directory that is missing is made, for this
   * user alone; a socket nobody listens on any more is replaced.
   * @param audioPort Of the StreamServer, for a Core to know.
   * @param store Outlives the server.
   * @throws std::exception when the socket cannot be had, as when another
   * transcoder listens on it.
   */
  ControlServer(boost::asio::io_context &ioc, TranscodeStore &store,
                std::filesystem::path path, uint16_t audioPort);
  ~ControlServer();

  /// Hangs up on every Core, which ends what it opened, and stops listening.
  void stop();

private:
  std::filesystem::path path;
  ConnectionListener<boost::asio::local::stream_protocol> listener;
};
