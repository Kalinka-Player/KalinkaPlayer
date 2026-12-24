#pragma once

#include "AudioEncoder.h"
#include "PcmConverter.h"
#include "SignalPath.h"
#include "StreamNodes.h"
#include "TranscodeRequest.h"

#include <cstdint>
#include <limits>
#include <memory>
#include <optional>
#include <stop_token>
#include <vector>

class DspStage;

/// What a run turned out to read and to put out.
struct TranscodeDescription {
  StreamAudioFormat source; ///< As decoded.
  PcmFormat output;
  /// None when the source does not state its length exactly.
  std::optional<uint64_t> durationMs;
  /// The last offset a run of the track can start at; none when its source
  /// cannot be sought.
  std::optional<uint64_t> lastStartOffsetMs;
  SignalPath path;
};

/**
 * @brief One run of a track through an audio graph of its own, from its source
 * to encoded bytes.
 *
 * It shares nothing with any other: its input, decoder and their threads are
 * its own and end with it. Running a request again gives the same bytes.
 * @note Not thread-safe; it belongs to the thread that pulls the bytes.
 */
class Transcode {
public:
  /**
   * @brief Opens the source and waits for its format.
   * @throws std::runtime_error when it cannot be read, decoded or converted.
   * @throws Cancelled once @p stop is requested.
   */
  Transcode(const TranscodeRequest &request, std::stop_token stop);
  ~Transcode();

  Transcode(const Transcode &) = delete;
  Transcode &operator=(const Transcode &) = delete;

  const TranscodeDescription &description() const { return described; }

  /**
   * @brief Appends the next stretch of the stream to @p out, waiting for it.
   * @return Whether there is more. A source that ends mid-block may add
   * nothing and still have more.
   * @throws As the constructor does. What came before stays valid.
   */
  bool next(std::vector<uint8_t> &out, std::stop_token stop);

  /// Thrown out of a wait that a stop token cut short.
  struct Cancelled {};

private:
  StreamNodes source;
  std::shared_ptr<DspStage> dsd;
  std::shared_ptr<AudioGraphOutputNode> decoded;
  TranscodeDescription described;
  std::optional<PcmConverter> converter;
  std::unique_ptr<AudioEncoder> encoder;
  size_t frameBytes = 0;
  /// Decoded frames still to take: past them the source is left unread.
  uint64_t framesWanted = std::numeric_limits<uint64_t>::max();
  std::vector<uint8_t> pcm;
  std::vector<int32_t> samples;

  /// Waits for @p bytes, or fewer at the end.
  /// @return The bytes held; 0 once the stream has ended.
  size_t await(size_t bytes, const std::stop_token &stop);
  /// The format of what is held, which await() has made certain of.
  StreamInfo heldFormat() const;
  /// The frames @p source has left from the request's start on; none when its
  /// length is unknown or only estimated.
  static std::optional<uint64_t> framesLeft(const TranscodeRequest &request,
                                            const StreamInfo &source);
};
