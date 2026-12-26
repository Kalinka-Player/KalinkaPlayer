#include "SmbRelay.h"

#include <algorithm>
#include <stdexcept>

namespace {
constexpr size_t kWindow = 4 * SmbFile::kPieceBytes;

void interrupted() { throw std::runtime_error("SMB reader cancelled"); }
} // namespace

SmbRelay::SmbRelay(const TranscodeRequest &request, std::stop_token stop)
    : location(parseSmbUri(request.uri).value()), credentials(request.smb),
      file(connect(stop)), length(file->size()) {}

std::unique_ptr<SmbFile> SmbRelay::connect(std::stop_token stop) {
  wake.clear();
  std::stop_callback cancel(stop, [this] { wake.raise(); });
  return std::make_unique<SmbFile>(location, credentials, wake, interrupted);
}

void SmbRelay::read(uint64_t offset, uint64_t end, std::vector<uint8_t> &bytes,
                    std::stop_token stop) {
  std::lock_guard lock(mutex);
  if (stop.stop_requested())
    interrupted();
  if (end > length || offset >= end)
    throw std::out_of_range("Invalid SMB range");
  if (!file)
    file = connect(stop);
  try {
    if (file->size() != length)
      throw std::runtime_error("SMB file changed");
    wake.clear();
    std::stop_callback cancel(stop, [this] { wake.raise(); });
    const auto count = std::min<uint64_t>(end - offset, kWindow);
    bytes.clear();
    bytes.reserve(count);
    for (size_t i = 0; i < count; i += SmbFile::kPieceBytes)
      file->ask(offset + i, count - i);
    while (bytes.size() < count) {
      auto block = file->next();
      bytes.insert(bytes.end(), block.begin(), block.end());
    }
  } catch (...) {
    file.reset();
    throw;
  }
}
