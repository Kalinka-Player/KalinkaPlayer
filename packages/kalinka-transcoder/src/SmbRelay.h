#pragma once

#include "SmbFile.h"

#include <mutex>
#include <stop_token>
#include <vector>

/** @brief One SMB connection shared by the range requests for a single file. */
class SmbRelay {
public:
  SmbRelay(const TranscodeRequest &request, std::stop_token stop);
  uint64_t size() const { return length; }

  /// Serialize bounded SMB reads while allowing independent HTTP writers.
  void read(uint64_t offset, uint64_t end, std::vector<uint8_t> &bytes,
            std::stop_token stop);

private:
  const SmbLocation location;
  const SmbCredentials credentials;
  std::mutex mutex;
  WakeSignal wake;
  std::unique_ptr<SmbFile> file;
  const uint64_t length;

  std::unique_ptr<SmbFile> connect(std::stop_token stop);
};
