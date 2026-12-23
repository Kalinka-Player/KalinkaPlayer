#pragma once

#include "TranscodeRequest.h"

#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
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
 * Calls block, but a raise of the wake signal runs `onWake` on the waiting
 * thread, which may throw to abandon the call. A file one of whose calls threw
 * is good only for destroying.
 * @note Not thread-safe.
 */
class SmbFile {
public:
  /// @throws std::runtime_error when the file cannot be opened.
  SmbFile(const SmbLocation &location, const SmbCredentials &credentials,
          WakeSignal &wake, std::function<void()> onWake);
  ~SmbFile();
  SmbFile(const SmbFile &) = delete;
  SmbFile &operator=(const SmbFile &) = delete;

  uint64_t size() const;
  /**
   * @brief Reads up to @p bytes from @p offset into @p dest, which must
   * outlive this file: a read abandoned midway may still be filling it.
   * @return The bytes read; 0 at the end.
   * @throws std::runtime_error when the server fails or stops answering.
   */
  size_t read(uint8_t *dest, size_t bytes, uint64_t offset);

private:
  struct Connection;
  std::unique_ptr<Connection> connection;
};
