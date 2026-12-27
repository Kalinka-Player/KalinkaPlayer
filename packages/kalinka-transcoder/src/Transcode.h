#pragma once

#include "AudioEncoder.h"
#include "AudioStreamSwitcher.h"
#include "PcmConverter.h"
#include "Playback.h"
#include "SignalPath.h"
#include "StreamNodes.h"
#include "TranscodeRequest.h"

#include <cstdint>
#include <functional>
#include <limits>
#include <memory>
#include <optional>
#include <stop_token>
#include <utility>
#include <vector>

class DsdToPcmProcessor;

/// @brief Owns decoder lifetimes and exposes only the active input to conversion.
class DecoderInput {
public:
  using Factory = std::function<std::unique_ptr<StreamNodes>(const TranscodeRequest &)>;

  explicit DecoderInput(Factory factory) : open(std::move(factory)) {}
  ~DecoderInput();
  bool canSeek() const { return inputs.canSeek(); }
  /// Throw if the decoder cannot reach the requested anchor exactly.
  void seek(uint64_t frame);
  size_t read(void *out, size_t bytes) { return inputs.read(out, bytes); }
  /// Waits for @p bytes, or fewer at the end.
  /// @return The bytes held; 0 once the stream has ended.
  size_t await(size_t bytes, const std::stop_token &stop,
               const Playback::ReaderPresent &present = {});
  /// Retire the previous decoder and wait for the replacement format.
  StreamInfo select(const TranscodeRequest &request, std::stop_token stop,
                    const Playback::ReaderPresent &present = {},
                    PreparedInput prepared = {});

private:
  Factory open;
  AudioStreamSwitcher inputs;
  std::unique_ptr<StreamNodes> source;
  void releaseInput();
};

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
  /// Additional PCM frames before the reported interval for renderer DSP.
  uint32_t historyFrames = 0;
  /// Input frames to retain for future replacements at a join.
  uint64_t seekHistoryFrames = 0;
};

/**
 * @brief A single reader owns the conversion graph until cancellation or EOF.
 * Compatible successors replace only the input and decoder.
 * @note All pulls belong to the same thread.
 */
class Transcode {
public:
  /**
   * @brief Opens the source and waits for its format.
   * @throws std::runtime_error when it cannot be read, decoded or converted.
   * @throws Cancelled once @p stop is requested.
   */
  Transcode(const TranscodeRequest &request, std::stop_token stop,
            std::shared_ptr<Playback> playback = {},
            DecoderInput::Factory open = openInput);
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
  bool next(std::vector<uint8_t> &out, std::stop_token stop,
            const Playback::ReaderPresent &present = {});

  /// Thrown out of a wait that a stop token cut short.
  struct Cancelled {};

private:
  DecoderInput input;
  std::shared_ptr<Playback> playback;
  uint64_t occurrence;
  std::unique_ptr<DsdToPcmProcessor> dsd;
  std::vector<double> converted;
  uint64_t ratio = 1;
  uint64_t priming = 0;
  uint64_t drainFrames = 0;
  std::vector<TranscodeRequest> preroll;
  uint64_t inputFrames = 0;
  uint64_t origin = 0;
  uint64_t discard = 0;
  uint64_t emitted = 0;
  bool exactTimeline = true;
  std::optional<uint64_t> limit;
  TranscodeDescription described;
  std::optional<PcmConverter> converter;
  std::unique_ptr<AudioEncoder> encoder;
  size_t frameBytes = 0;
  std::vector<uint8_t> pcm;
  std::vector<int32_t> samples;

  void convert(const uint8_t *data, size_t frames);
  bool advance(std::stop_token stop, const Playback::ReaderPresent &present);
};
