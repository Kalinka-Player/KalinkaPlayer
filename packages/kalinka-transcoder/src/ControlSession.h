#pragma once

#include "TranscodeStore.h"

#include <chrono>
#include <cstdint>
#include <functional>
#include <map>
#include <string>
#include <thread>

namespace kalinka::transcoder::v1 {
class Open;
}

/**
 * @brief One Core's connection: opens and closes streams as it is told.
 *
 * Each track is opened on a thread of its own, so a slow source holds up no
 * other. Every stream it opened ends with it.
 * @note Its calls belong to one thread.
 */
class ControlSession {
public:
  /// Called from any thread, also while the session is being destroyed.
  using Send = std::function<void(std::string message)>;

  /// A reader comes at once; a stream without one was forgotten.
  static constexpr std::chrono::milliseconds kUnreadLimit =
      std::chrono::seconds(30);

  /**
   * @param store Outlives the session.
   * @param unreadLimit How long an open stream waits for its first reader
   * before it is closed.
   */
  ControlSession(TranscodeStore &store, Send send,
                 std::chrono::milliseconds unreadLimit = kUnreadLimit);
  ~ControlSession();

  /// Tells the Core where streams are read, before anything else.
  void greet(uint16_t audioPort);
  void onMessage(const std::string &data);

private:
  TranscodeStore &store;
  const Send send;
  const std::chrono::milliseconds unreadLimit;
  /// An expired reader id can already belong to another control connection.
  struct Opening {
    std::weak_ptr<OpenTranscode> owner;
    std::jthread worker;
  };
  std::map<std::string, Opening> streams;

  std::shared_ptr<OpenTranscode> owned(const std::string &id) const;
  void open(const kalinka::transcoder::v1::Open &message);
  void close(const std::string &id);
  void forgetRefused();
};
