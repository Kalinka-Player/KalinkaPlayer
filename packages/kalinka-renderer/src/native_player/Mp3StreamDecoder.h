#ifndef MP3STREAMDECODER_H
#define MP3STREAMDECODER_H

#include "SourceStreamDecoder.h"

#include <memory>
#include <vector>

/// How a file is sought: on the frame asked for, for which the whole file is
/// read once, or near it, for which nothing before it is.
enum class Mp3Seek { Exact, Estimated };

/**
 * @brief MPEG audio input, decoded to interleaved signed 16-bit PCM.
 *
 * Seekable files of known length are indexed and decoded up to the start of
 * trailing metadata. Mp3Seek::Estimated skips the index and estimates duration
 * unless a tag states it. Sequential or unmeasured sources play frame by frame
 * as they arrive, even past the length a gapless tag gives. The worker owns
 * minimp3 and everything it reads.
 */
class Mp3StreamDecoder final : public SourceStreamDecoder {
public:
  /// @param startOffsetMs Where decoding begins, instead of at the start.
  Mp3StreamDecoder(std::optional<StreamId> streamId, size_t bufferSize,
                   size_t startOffsetMs = 0, Mp3Seek seeking = Mp3Seek::Exact);
  ~Mp3StreamDecoder() override;

private:
  /// How PCM is made: one way for a file, one for a broadcast.
  class Codec;
  class FileCodec;
  class BroadcastCodec;

  const Mp3Seek seeking;
  std::unique_ptr<Codec> codec;
  /// Read to learn what the source is, and played back before it.
  std::vector<uint8_t> prefix;
  size_t prefixUsed = 0;

  std::string name() const override { return "MP3"; }
  StreamInfo open() override;
  bool decodeNext() override;
  void seekSource(uint64_t frame) override;
  void close() override;
  void forget() override;

  /// Reads as readSome() does, or as readAvailable() when @p partial, taking
  /// the prefix first.
  size_t readInput(void *dest, size_t bytes, bool partial);
  /// Where the next byte read comes from.
  uint64_t inputPosition() const;
};

#endif // MP3STREAMDECODER_H
