#pragma once

#include "AudioGraphNode.h"
#include "ByteRing.h"
#include "SmbFile.h"
#include "Utils.h"

#include <memory>
#include <optional>
#include <string>
#include <thread>
#include <vector>

/**
 * @brief The bytes of a file on an SMB share, read ahead by a thread of its
 * own.
 *
 * It connects in the background: until the file is open it is PREPARING, and
 * a failure to open it is the ERROR state. A connection lost later is made
 * again and reading goes on from the same byte, unless the file has changed
 * size meanwhile.
 * @note read(), the waits and seekTo() belong to one thread.
 */
class SmbInputNode final : public AudioGraphOutputNode {
public:
  static constexpr size_t kReadAhead = 1024 * 1024;

  /// @param uri As parseSmbUri() takes it.
  /// @param readAhead Bytes held for the reader. What is held when it seeks or
  /// stops was read for nothing.
  /// @throws std::runtime_error when @p uri names no file on a share.
  SmbInputNode(std::optional<StreamId> id, const std::string &uri,
               SmbCredentials credentials, size_t readAhead = kReadAhead);
  ~SmbInputNode() override;

  size_t read(void *data, size_t size) override;
  size_t waitForData(std::stop_token token = {}, size_t size = 1) override;
  size_t waitForDataFor(std::stop_token token,
                        std::chrono::milliseconds timeout,
                        size_t size) override;
  /// Waits for the file to be open first. A place past the end is the end.
  size_t seekTo(size_t offset) override;

private:
  /// Thrown through a wait on the server when the node is being destroyed.
  struct Stopped {};

  const SmbLocation location;
  const SmbCredentials credentials;
  ByteRing ring;
  WakeSignal wake;
  Signal<size_t> seekSignal;

  // The reading thread's own.
  std::optional<uint64_t> size;
  uint64_t position = 0;
  /// Whether a seek has made the read under way useless.
  bool moved = false;
  std::vector<uint8_t> chunk;

  std::jthread worker; ///< Last, so it ends before what it uses goes.

  void run(std::stop_token token);
  std::unique_ptr<SmbFile> open(std::stop_token token);
  /// Reads on from `position`, making @p file when there is none.
  void readNext(std::unique_ptr<SmbFile> &file, std::stop_token token);
  void onWake(std::stop_token token);
  void answerSeek();
  void finishIfDrained();
  StreamInfo info() const;
};
