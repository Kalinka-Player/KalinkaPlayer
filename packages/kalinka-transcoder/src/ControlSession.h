#pragma once

#include "TranscodeStore.h"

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

  /// @param store Outlives the session.
  ControlSession(TranscodeStore &store, Send send);
  ~ControlSession();

  void onMessage(const std::string &data);

private:
  TranscodeStore &store;
  const Send send;
  /// The streams opened here, with what opens each.
  std::map<std::string, std::jthread> streams;

  void open(const kalinka::transcoder::v1::Open &message);
  void close(const std::string &id);
  void forgetRefused();
};
