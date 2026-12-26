#include "VorbisEncoder.h"

#include <vorbis/vorbisenc.h>

#include <algorithm>
#include <stdexcept>
#include <utility>

namespace {
constexpr float kQuality = 0.8f;
constexpr int kSerial = 1;
constexpr float kFullScale = 2147483648.0f;
// libvorbis never shrinks its input buffer.
constexpr size_t kBlockFrames = 1024;

void append(const ogg_page &page, std::vector<uint8_t> &out) {
  out.insert(out.end(), page.header, page.header + page.header_len);
  out.insert(out.end(), page.body, page.body + page.body_len);
}
} // namespace

VorbisEncoder::VorbisEncoder(const PcmFormat &format)
    : channels(format.channels) {
  pending.reserve(kBlockFrames * channels);
  vorbis_info_init(&info);
  if (vorbis_encode_init_vbr(&info, format.channels, format.sampleRate,
                             kQuality)) {
    vorbis_info_clear(&info);
    throw std::runtime_error("Vorbis cannot carry this sample rate");
  }
  vorbis_comment_init(&comment);
  vorbis_analysis_init(&dsp, &info);
  vorbis_block_init(&dsp, &block);
  ogg_stream_init(&stream, kSerial);
}

VorbisEncoder::~VorbisEncoder() {
  ogg_stream_clear(&stream);
  vorbis_block_clear(&block);
  vorbis_dsp_clear(&dsp);
  vorbis_comment_clear(&comment);
  vorbis_info_clear(&info);
}

void VorbisEncoder::encode(std::span<const int32_t> samples,
                           std::vector<uint8_t> &out) {
  begin(out);
  // The initial Vorbis analysis window must be independent of track splits.
  while (!samples.empty()) {
    const auto take =
        std::min(samples.size(), kBlockFrames * channels - pending.size());
    pending.insert(pending.end(), samples.begin(), samples.begin() + take);
    samples = samples.subspan(take);
    if (pending.size() == kBlockFrames * channels)
      submit(out);
  }
}

void VorbisEncoder::submit(std::vector<uint8_t> &out) {
  const auto frames = pending.size() / channels;
  float **planes = vorbis_analysis_buffer(&dsp, int(frames));
  for (size_t i = 0; i < frames; ++i)
    for (unsigned c = 0; c < channels; ++c)
      planes[c][i] = float(pending[i * channels + c]) / kFullScale;
  pending.clear();
  vorbis_analysis_wrote(&dsp, int(frames));
  drain(out);
}

void VorbisEncoder::finish(std::vector<uint8_t> &out) {
  begin(out);
  if (!pending.empty())
    submit(out);
  vorbis_analysis_wrote(&dsp, 0);
  drain(out);
}

void VorbisEncoder::begin(std::vector<uint8_t> &out) {
  if (std::exchange(started, true))
    return;
  ogg_packet identification, comments, codebooks;
  vorbis_analysis_headerout(&dsp, &comment, &identification, &comments,
                            &codebooks);
  for (auto *packet : {&identification, &comments, &codebooks})
    ogg_stream_packetin(&stream, packet);
  // The Vorbis spec starts audio on a new page.
  ogg_page page;
  while (ogg_stream_flush(&stream, &page))
    append(page, out);
}

void VorbisEncoder::drain(std::vector<uint8_t> &out) {
  while (vorbis_analysis_blockout(&dsp, &block) == 1) {
    vorbis_analysis(&block, nullptr);
    vorbis_bitrate_addblock(&block);
    ogg_packet packet;
    while (vorbis_bitrate_flushpacket(&dsp, &packet)) {
      ogg_stream_packetin(&stream, &packet);
      ogg_page page;
      // Quiet passages can take seconds to fill a page by byte count.
      const auto emit = packet.granulepos - pageEnd >= info.rate / 25
                            ? ogg_stream_flush
                            : ogg_stream_pageout;
      while (emit(&stream, &page)) {
        append(page, out);
        pageEnd = std::max(pageEnd, ogg_page_granulepos(&page));
      }
    }
  }
}
