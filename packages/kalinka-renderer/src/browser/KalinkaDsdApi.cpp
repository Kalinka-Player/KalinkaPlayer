// The WebAssembly module's C interface: a DSD file in, PCM for Web Audio
// or fragmented MP4 of FLAC frames out. The caller fetches the file. A returned
// pointer stays valid until the next call on the same handle.
#include "browser/DsdPcmStream.h"
#include "browser/FlacFragments.h"
#include "dsp/dsd/DsdGainSetting.h"
#include "dsp/output/Quantiser.h"

#include <emscripten/emscripten.h>

#include <cmath>
#include <exception>
#include <memory>
#include <string>
#include <vector>

#define KDSD_API extern "C" EMSCRIPTEN_KEEPALIVE

namespace {
/// FLAC blocks one media segment holds at most: 0.37 s at 88.2 kHz.
constexpr size_t kSegmentFrames = 8 * FlacFragments::kBlock;
constexpr uint64_t kDitherSeed = 0x6b616c696e6b61;

std::string lastError;

template <class Result, class Call> Result guarded(Result failed, Call call) {
  try {
    lastError.clear();
    return call();
  } catch (const std::exception &e) {
    lastError = e.what();
  } catch (...) {
    lastError = "DSD conversion failed";
  }
  return failed;
}
} // namespace

struct KalinkaDsd {
  KalinkaDsd(std::unique_ptr<DsdPcmStream> opened, const char *level)
      : stream(std::move(opened)),
        fragments(stream->pcmRate(), stream->channels(), stream->frames()),
        quantiser(kSegmentFrames, stream->channels(), kDitherSeed),
        gain(std::pow(10.0, dsdGainDb(level) / 20.0)),
        planes(stream->channels(), std::vector<double>(kSegmentFrames)),
        samples(kSegmentFrames * stream->channels()) {
    for (auto &plane : planes)
      targets.push_back(plane.data());
  }

  std::unique_ptr<DsdPcmStream> stream;
  FlacFragments fragments;
  Quantiser quantiser;
  double gain;
  std::vector<std::vector<double>> planes;
  std::vector<double *> targets;
  std::vector<int32_t> samples;
  /// What the last call handed back.
  std::vector<uint8_t> out;
};

/// Why the last call failed; empty when it did not, or when kdsd_open() only
/// wants more of the file.
KDSD_API const char *kdsd_error() { return lastError.c_str(); }

/// Reads the header from the file's first @p size bytes. @return Null when
/// they stop short of the audio or, with kdsd_error() set, when the file
/// cannot play.
KDSD_API KalinkaDsd *kdsd_open_config(const uint8_t *head, size_t size,
                                      const char *rate, const char *filter,
                                      const char *gain) {
  return guarded<KalinkaDsd *>(nullptr, [&]() -> KalinkaDsd * {
    auto stream = DsdPcmStream::open({head, size}, rate, filter);
    return stream ? new KalinkaDsd(std::move(stream), gain) : nullptr;
  });
}

// Older pages can still open a file with the original browser defaults.
KDSD_API KalinkaDsd *kdsd_open(const uint8_t *head, size_t size) {
  return kdsd_open_config(head, size, "auto", "auto", "safe");
}

KDSD_API void kdsd_close(KalinkaDsd *dsd) { delete dsd; }

KDSD_API unsigned kdsd_channels(const KalinkaDsd *dsd) {
  return dsd->stream->channels();
}
KDSD_API unsigned kdsd_dsd_rate(const KalinkaDsd *dsd) {
  return dsd->stream->dsdRate();
}
KDSD_API unsigned kdsd_pcm_rate(const KalinkaDsd *dsd) {
  return dsd->stream->pcmRate();
}
/// The track's length in PCM frames; a double, as JavaScript takes 64 bits.
KDSD_API double kdsd_frames(const KalinkaDsd *dsd) {
  return double(dsd->stream->frames());
}

/// The PCM frame the next segment starts at.
KDSD_API double kdsd_position(const KalinkaDsd *dsd) {
  return double(dsd->stream->position());
}

/// The size of what the last call handed back.
KDSD_API size_t kdsd_size(const KalinkaDsd *dsd) { return dsd->out.size(); }

/// The initialization segment, which every media segment follows.
KDSD_API const uint8_t *kdsd_initialization(KalinkaDsd *dsd) {
  dsd->out = dsd->fragments.initialization();
  return dsd->out.data();
}

/// Starts again at PCM frame @p frame. MP4 needs a FLAC block boundary. @return
/// The file offset to fetch from, or -1 with kdsd_error() set.
KDSD_API double kdsd_seek(KalinkaDsd *dsd, double frame) {
  return guarded(-1.0, [&] { return double(dsd->stream->seek(uint64_t(frame))); });
}

/// Hands over the file's next @p size bytes. @return 0 with kdsd_error() set
/// when they cannot be read.
KDSD_API int kdsd_feed(KalinkaDsd *dsd, const uint8_t *bytes, size_t size) {
  return guarded(0, [&] {
    dsd->stream->feed({bytes, size});
    return 1;
  });
}

/// Whether the whole track has been handed out as segments.
KDSD_API int kdsd_ended(const KalinkaDsd *dsd) {
  return dsd->stream->fed() && !dsd->stream->ready();
}

namespace {
size_t takePcm(KalinkaDsd *dsd) {
  auto &stream = *dsd->stream;
  if (!stream.ready() || (!stream.fed() && stream.ready() < kSegmentFrames))
    return 0;
  const size_t count = stream.take(dsd->targets.data(), kSegmentFrames);
  dsd->quantiser.pack(dsd->targets.data(), stream.channels(), count,
                      {dsd->gain, dsd->gain, count}, PCM24_LE, 24,
                      dsd->samples.data());
  return count;
}
} // namespace

/// The next block for Web Audio, signed 24-bit samples in interleaved int32s.
/// The change in kdsd_position() gives the frame count. As with kdsd_segment(),
/// null means feed more bytes, end of file, or failure (see kdsd_error()).
KDSD_API const int32_t *kdsd_pcm(KalinkaDsd *dsd) {
  return guarded<const int32_t *>(nullptr, [&]() {
    return takePcm(dsd) ? dsd->samples.data() : nullptr;
  });
}

/// The next media segment once a whole one is ready, or the rest after the
/// file's last byte. @return Null when more of the file is needed, at the end,
/// or with kdsd_error() set on failure.
KDSD_API const uint8_t *kdsd_segment(KalinkaDsd *dsd) {
  return guarded<const uint8_t *>(nullptr, [&]() -> const uint8_t * {
    const uint64_t first = dsd->stream->position();
    const size_t count = takePcm(dsd);
    if (!count)
      return nullptr;
    const unsigned channels = dsd->stream->channels();
    dsd->out = dsd->fragments.segment(
        first, std::span(dsd->samples).first(count * channels));
    return dsd->out.data();
  });
}
