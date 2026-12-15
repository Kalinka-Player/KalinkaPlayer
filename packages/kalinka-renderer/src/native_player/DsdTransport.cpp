#include "DsdTransport.h"

#include <stdexcept>

unsigned dsdBitsPerFrame(AudioSampleFormat format) {
  if (!isDsd(format) || !sampleSize(format))
    throw std::invalid_argument("Not a DSD transport");
  return isDop(format) ? 16 : sampleSize(format) * 8;
}

void stampDopMarkers(std::span<uint8_t> output, unsigned channels,
                     AudioSampleFormat format, uint64_t &frame) {
  if (!isDop(format))
    return;
  const auto width = sampleSize(format);
  if (!channels || output.size() % (channels * width))
    throw std::invalid_argument("Incomplete DoP output frame");
  const size_t marker = format == DOP32_LE ? 3 : 2;
  for (size_t at = 0; at < output.size(); at += channels * width) {
    for (unsigned c = 0; c < channels; ++c) {
      auto *sample = output.data() + at + c * width;
      sample[marker] = (frame & 1) ? 0xfa : 0x05;
      if (format == DOP32_LE)
        sample[0] = 0;
      if (format == DOP24_LE)
        sample[3] = 0;
    }
    ++frame;
  }
}

std::vector<uint8_t> packDsd(std::vector<uint8_t> input, unsigned channels,
                             AudioSampleFormat format, uint64_t firstFrame) {
  if (!channels || input.size() % channels)
    throw std::invalid_argument("Incomplete DSD channel frame");
  if (format == DSD_U8 || format == DSD_RAW)
    return input;
  const unsigned count = dsdBitsPerFrame(format) / 8;
  const size_t frames = (input.size() / channels + count - 1) / count;
  const size_t width = sampleSize(format);
  std::vector<uint8_t> result(frames * channels * width, 0);
  for (size_t f = 0; f < frames; ++f) {
    for (unsigned c = 0; c < channels; ++c) {
      auto *dst = result.data() + (f * channels + c) * width;
      const unsigned offset = format == DOP32_LE ? 1 : 0;
      for (unsigned b = 0; b < count; ++b) {
        const auto index = (f * count + b) * channels + c;
        const bool bigEndian = format == DSD_U16_BE || format == DSD_U32_BE;
        dst[offset + (bigEndian ? b : count - 1 - b)] =
            index < input.size() ? input[index] : 0x69;
      }
      if (isDop(format))
        dst[offset + 2] = ((firstFrame + f) & 1) ? 0xfa : 0x05;
    }
  }
  return result;
}
