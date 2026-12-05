#pragma once

#include "SourceStreamDecoder.h"

#include <mpc/mpcdec.h>

#include <array>
#include <memory>

/**
 * @brief Musepack SV7 and SV8 input, decoded by libmpcdec to interleaved
 * 32-bit float PCM.
 *
 * Mono and stereo, in files of up to 2 GiB, as far as libmpcdec's 32-bit
 * offsets reach. libmpcdec opens an SV8 file by reading the seek table at its
 * end, so one plays only from a source that seeks, and one cut short fails to
 * open; an SV7 file cut short plays up to the cut, then fails. libmpcdec and
 * everything it reads belong to the worker.
 */
class MusepackStreamDecoder final : public SourceStreamDecoder {
public:
  /// @param startOffsetMs Where decoding begins, instead of at the start.
  MusepackStreamDecoder(std::optional<StreamId> streamId, size_t bufferSize,
                        size_t startOffsetMs = 0);
  ~MusepackStreamDecoder() override;

private:
  struct DemuxDeleter {
    void operator()(mpc_demux *demux) const noexcept { mpc_demux_exit(demux); }
  };

  mpc_reader reader;
  std::unique_ptr<mpc_demux, DemuxDeleter> demux;
  /// A call cut short by its input leaves libmpcdec's buffer and seek table
  /// in doubt, so the next seek starts from a fresh demuxer.
  bool reopenBeforeSeek = false;
  /// Set while libmpcdec seeks. Its SV8 seek reads on until it has passed
  /// enough audio blocks, whatever the reader answers, so once a callback has
  /// failed the reader hands it empty ones to end the walk.
  bool seeking = false;
  std::array<MPC_SAMPLE_FORMAT, MPC_DECODER_BUFFER_LENGTH> pcm;

  std::string name() const override { return "Musepack"; }
  StreamInfo open() override;
  bool decodeNext() override;
  void seekSource(uint64_t frame) override;
  void close() override;
  void forget() override;

  /// Reads the header from the start of the source.
  void openDemuxer();
  mpc_int32_t readInput(void *data, mpc_int32_t size);
  bool seekInput(mpc_int32_t offset);
  static mpc_int32_t readCallback(mpc_reader *reader, void *data,
                                  mpc_int32_t size) noexcept;
  static mpc_bool_t seekCallback(mpc_reader *reader,
                                 mpc_int32_t offset) noexcept;
  static mpc_int32_t tellCallback(mpc_reader *reader) noexcept;
  static mpc_int32_t sizeCallback(mpc_reader *reader) noexcept;
  static mpc_bool_t canSeekCallback(mpc_reader *reader) noexcept;
  /// Rethrows what a callback caught, then fails on a failed @p status.
  void check(mpc_status status, const char *operation);
};
