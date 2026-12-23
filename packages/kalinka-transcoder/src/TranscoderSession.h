#pragma once

#include "Identity.h"
#include "TranscodeStore.h"

#include <cstdint>
#include <functional>
#include <string>

namespace kalinka::renderer::v1 {
class Envelope;
}

/**
 * @brief The transcoder's side of its link to the Core: registers, then opens
 * and closes transcodes as it is told. It moves no bytes itself.
 *
 * Every transcode ends when the link is lost, since the Core that opened it
 * forgets it then too.
 * @note Single-threaded, on the io_context's thread.
 */
class TranscoderSession {
public:
  /// What the session needs of the link.
  struct Wire {
    std::function<void(std::string data)> send;
    /// The Core will never take this transcoder.
    std::function<void()> giveUp;
  };

  /// @param store Outlives the session.
  TranscoderSession(std::string coreName, Identity identity,
                    std::string friendlyName, uint16_t streamPort,
                    TranscodeStore &store, Wire wire);

  void onUp();
  void onMessage(const std::string &data);
  void onDown();
  /// What to say last before hanging up on purpose.
  std::string shutdownFrame();

private:
  const std::string coreName;
  const Identity identity;
  const std::string friendlyName;
  const uint16_t streamPort;
  TranscodeStore &store;
  const Wire wire;
  uint64_t lastMessageId = 0;

  void open(const kalinka::renderer::v1::Envelope &request);
  std::string serialize(kalinka::renderer::v1::Envelope &envelope);
};
