#pragma once

#include "FileInputNode.h"
#include "FlacStreamDecoder.h"
#include "StateMonitor.h"
#include "Transcode.h"
#include "VorbisStreamDecoder.h"

#include <gtest/gtest.h>
#include <unistd.h>

#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <string>
#include <vector>

using Bytes = std::vector<uint8_t>;

/// A directory of the test's own, removed with it.
class ScratchDir {
public:
  ScratchDir() {
    auto pattern =
        (std::filesystem::temp_directory_path() / "transcoder-XXXXXX").string();
    if (!mkdtemp(pattern.data()))
      throw std::runtime_error("mkdtemp");
    dir = pattern;
  }
  ~ScratchDir() { std::filesystem::remove_all(dir); }
  ScratchDir(const ScratchDir &) = delete;
  ScratchDir &operator=(const ScratchDir &) = delete;

  std::string path(const std::string &name) const {
    return (dir / name).string();
  }

  std::string write(const std::string &name, const Bytes &bytes) const {
    const auto path = (dir / name).string();
    std::ofstream(path, std::ios::binary)
        .write(reinterpret_cast<const char *>(bytes.data()),
               std::streamsize(bytes.size()));
    return path;
  }

private:
  std::filesystem::path dir;
};

struct Decoded {
  StreamInfo info;
  Bytes pcm;
};

/// Reads @p node to its end.
inline Decoded drain(AudioGraphOutputNode &node) {
  Decoded result{};
  const auto deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(20);
  uint8_t block[8192];
  while (std::chrono::steady_clock::now() < deadline) {
    if (node.waitForDataFor({}, std::chrono::milliseconds(50), 1)) {
      if (const auto info = node.getState().streamInfo)
        result.info = *info;
      const auto count = node.read(block, sizeof block);
      result.pcm.insert(result.pcm.end(), block, block + count);
      continue;
    }
    const auto state = node.getState();
    if (state.state == AudioGraphNodeState::ERROR)
      ADD_FAILURE() << state.toString();
    if (state.state == AudioGraphNodeState::ERROR ||
        state.state == AudioGraphNodeState::FINISHED)
      return result;
  }
  ADD_FAILURE() << "never finished";
  return result;
}

/// The renderer's own decoder over the FLAC file @p path.
inline Decoded decodeFlac(const std::string &path) {
  FlacStreamDecoder decoder(1, 1 << 20);
  const auto input = std::make_shared<FileInputNode>(1, path);
  decoder.connectTo(input);
  auto decoded = drain(decoder);
  decoder.disconnect(input);
  return decoded;
}

inline Decoded decodeFlac(const Bytes &flac) {
  ScratchDir dir;
  return decodeFlac(dir.write("out.flac", flac));
}

inline Decoded decodeVorbis(const Bytes &ogg) {
  ScratchDir dir;
  VorbisStreamDecoder decoder(1, 1 << 20);
  const auto input =
      std::make_shared<FileInputNode>(1, dir.write("out.ogg", ogg));
  decoder.connectTo(input);
  auto decoded = drain(decoder);
  decoder.disconnect(input);
  return decoded;
}

inline Bytes transcodeAll(const TranscodeRequest &request) {
  Transcode transcode(request, {});
  Bytes out;
  while (transcode.next(out, {})) {
  }
  return out;
}

inline std::string testFile(const std::string &name) {
  return std::string(KALINKA_TEST_FILES_DIR) + "/" + name;
}

inline std::string testData(const std::string &name) {
  return std::string(KALINKA_TEST_DATA_DIR) + "/" + name;
}

inline TranscodeRequest fileRequest(const std::string &path,
                                    AudioFormat format) {
  TranscodeRequest request;
  request.uri = "file://" + path;
  request.format = format;
  return request;
}
