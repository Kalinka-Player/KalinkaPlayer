#pragma once

#include "TranscodeRequest.h"

#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <span>
#include <string>

/// Where a file sits: `server` is the host with its port, if one was given.
struct SmbLocation {
  std::string server;
  std::string share;
  std::string path;
};

/// Reads smb://host[:port]/share/path, the path as it is, not
/// percent-decoded; none when a part is missing.
std::optional<SmbLocation> parseSmbUri(const std::string &uri);

/**
 * @brief Lets one thread interrupt another that waits on a file descriptor.
 */
class WakeSignal {
public:
  WakeSignal();
  ~WakeSignal();
  WakeSignal(const WakeSignal &) = delete;
  WakeSignal &operator=(const WakeSignal &) = delete;

  /// Ends the current wait, or the next one if none is under way. From any
  /// thread.
  void raise();
  /// Forgets a raise() that has been seen.
  void clear();
  /// Waits for raise(), or until @p timeout.
  void waitFor(std::chrono::milliseconds timeout);
  int fd() const { return event; }

private:
  const int event;
};

/**
 * @brief One file on an SMB share, open for reading over a connection of its
 * own.
 *
 * Several pieces can be asked for at once, so that the link does not stand idle
 * for a round trip between them.
 *
 * Opening and next() block, but a raise of the wake signal runs `onWake` on the
 * waiting thread, which may throw to abandon the call, or call forget(). A file
 * one of whose calls threw is good only for destroying.
 * @note Not thread-safe.
 */
class SmbFile {
public:
  /// The most one ask() brings, which every server sends in one reply.
  static constexpr size_t kPieceBytes = 64 * 1024;

  /// @throws std::runtime_error when the file cannot be opened.
  SmbFile(const SmbLocation &location, const SmbCredentials &credentials,
          WakeSignal &wake, std::function<void()> onWake);
  ~SmbFile();
  SmbFile(const SmbFile &) = delete;
  SmbFile &operator=(const SmbFile &) = delete;

  uint64_t size() const;
  /// Asks for the piece at @p offset, which is before the end, without waiting
  /// for it.
  void ask(uint64_t offset, size_t maximum = kPieceBytes);
  /// The bytes asked for that next() is yet to bring.
  size_t asked() const;
  /**
   * @brief Waits for the piece asked for first, and brings all of it.
   * @return Valid until the next call; empty when forget() ended the wait.
   * @throws std::runtime_error when the server fails or stops answering.
   */
  std::span<const uint8_t> next();
  /// Has next() bring nothing of what has been asked for so far.
  void forget();

private:
  struct Connection;
  std::unique_ptr<Connection> connection;
};
