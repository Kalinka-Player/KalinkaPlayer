#pragma once

#include "AudioFormat.h"
#include "AudioGraphNode.h"
#include "Config.h"
#include "DsdContainer.h"

#include <expected>
#include <functional>
#include <list>
#include <memory>
#include <optional>
#include <string>

/// How a track of one format is fetched over HTTP.
struct HttpBuffering {
  /// Bytes held between the network and the decoder.
  size_t buffer;
  /// Bytes asked for at a time; 0 asks for the rest of the stream at once.
  size_t request;
};

/// The buffering @p config gives a track of @p format. DSD has its own
/// buffer and asks for half of it at a time: DSD512 carries 5.6 MB a second,
/// fifteen requests a second at PCM's 384,000 bytes.
HttpBuffering httpBuffering(const Config &config, AudioFormat format);

/// Opens the bytes behind a URL for the decoder of @p format.
using InputFactory = std::function<std::shared_ptr<AudioGraphOutputNode>(
    StreamId id, const std::string &url, AudioFormat format)>;

/// Reads `file://` URLs from disk and any other over HTTP, buffered as
/// @p config says. The path of a `file://` URL is taken as it is, not
/// percent-decoded.
InputFactory fileOrHttpInput(const Config &config);

/// How a DSD track is to leave its container, or why none may be opened.
using DsdOutput = std::expected<DsdContainer::SelectOutput, std::string>;

/**
 * @brief The nodes that turn one source into audio frames: its input and its
 * decoder, connected.
 *
 * A DASH source is its decoder alone, which fetches for itself, and a
 * `tone://` one the generator alone. A source that cannot be decoded is a
 * single node in the ERROR state, so it fails only when it is read.
 */
class StreamNodes {
public:
  const std::string url;
  const StreamId id;

  /**
   * @param config Its `input.` and `decoder.` keys.
   * @param dsd What a DSD source leaves its container as.
   * @param openInput Called at most once, during construction.
   * @throws std::runtime_error when the input cannot be opened.
   */
  StreamNodes(StreamId id, const std::string &url, const Config &config,
              const DsdOutput &dsd, AudioFormat format, size_t startOffsetMs,
              std::optional<FrameRange> range, const InputFactory &openInput);
  StreamNodes(StreamNodes &&other) = default;
  ~StreamNodes();

  /// The node the audio frames are read from.
  const std::shared_ptr<AudioGraphOutputNode> &output() const {
    return nodeChain.back();
  }

private:
  std::list<std::shared_ptr<AudioGraphOutputNode>> nodeChain;
};
