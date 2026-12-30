#pragma once

#include "SmbFile.h"

#include <condition_variable>
#include <mutex>
#include <thread>
#include <vector>

struct smb2_context;
struct smb2fh;

/// A share session pinned in memory for its asynchronous close callback.
class SmbSession {
public:
  SmbSession(const SmbLocation &location, const SmbCredentials &credentials);
  SmbSession(const SmbSession &) = delete;
  SmbSession &operator=(const SmbSession &) = delete;

  /// The server includes the port. A different login needs a new handshake.
  bool matches(const SmbLocation &location, const SmbCredentials &login) const;
  /// Borrowed only by the current reader.
  smb2_context *get() const { return context.get(); }

  /// Close without tying the departing reader to a network round trip.
  bool close(smb2fh &file);
  /// Empty until the previous file has been closed on the server.
  std::optional<int> closeStatus() const { return closed; }

private:
  const std::string server, share;
  const SmbCredentials credentials;
  std::optional<int> closed = 0;
  std::unique_ptr<smb2_context, void (*)(smb2_context *)> context;
};

/// Idle shares only. A miss never waits for playback or another reader.
class SmbSessionPool {
public:
  explicit SmbSessionPool(
      size_t capacity = 8,
      std::chrono::milliseconds lifetime = std::chrono::minutes(1));
  static SmbSessionPool &shared();

  /// Returns exclusive ownership, or null on a miss.
  std::unique_ptr<SmbSession> take(const SmbLocation &location,
                                   const SmbCredentials &credentials);
  /// Give back a context that has no callbacks into the departing reader.
  void put(std::unique_ptr<SmbSession> session);

private:
  using Clock = std::chrono::steady_clock;
  struct Entry {
    Clock::time_point expires;
    std::unique_ptr<SmbSession> session;
  };

  void expire(std::stop_token stop);
  const size_t capacity;
  const std::chrono::milliseconds lifetime;
  std::mutex mutex;
  std::condition_variable_any changed;
  std::vector<Entry> idle;
  std::jthread worker;
};
