#include "DsdTransport.h"
#include "dsp/output/LevelMeter.h"

#include <algorithm>
#include <array>
#include <cstdio>
#include <ctime>
#include <random>

namespace {
void measure(const StreamAudioFormat &format, const std::vector<uint8_t> &input,
             bool enabled, bool spectrum) {
  LevelMeter meter;
  meter.setOutputFormat(format);
  meter.enable(enabled, spectrum);
  const size_t frames = format.sampleRate / 100;
  const size_t bytes =
      frames * format.channels * sampleSize(format.sampleFormat);
  const auto start = LevelMeter::Clock::now();
  size_t windows = 0;
  double checksum = 0;
  std::array<double, 3> times;
  for (auto &time : times) {
    const auto before = std::clock();
    for (size_t i = 0; i < 100; ++i) {
      meter.measureDsd(input.data() + (i % 10) * bytes, frames);
      if (!meter.awaitsTiming())
        continue;
      const auto at = start + i * LevelMeter::kWindow;
      meter.written(0, format.sampleRate, at);
      if (i % 4 != 3)
        continue;
      for (const auto &window : meter.heardBy(at)) {
        ++windows;
        checksum += window.rms[0] + window.rms[1];
        if (window.spectrum)
          for (auto b : *window.spectrum)
            checksum += b;
      }
    }
    time = 100. * (std::clock() - before) / CLOCKS_PER_SEC;
  }
  std::ranges::sort(times);
  std::printf("DSD%u %s %s %.2f%% (%.2f-%.2f) %zu windows check %.5f\n",
              format.dsdSampleRate / 44100,
              sampleFormatToString(format.sampleFormat),
              !enabled   ? "off"
              : spectrum ? "both"
                         : "VU",
              times[1], times[0], times[2], windows, checksum);
  std::fflush(stdout);
}
} // namespace

int main() {
  std::mt19937 rng(42);
  for (unsigned multiple : {64u, 128u, 256u, 512u, 1024u}) {
    const unsigned rate = 44100 * multiple;
    std::vector<uint8_t> raw(rate / 8 * 2 / 10);
    for (auto &b : raw)
      b = uint8_t(rng());
    for (auto transport : {DSD_U32_LE, DOP32_LE}) {
      const StreamAudioFormat format{rate / dsdBitsPerFrame(transport), 2,
                                     unsigned(sampleBits(transport)), transport,
                                     rate};
      const auto packed = packDsd(raw, 2, transport, 0);
      measure(format, packed, false, false);
      measure(format, packed, true, false);
      measure(format, packed, true, true);
    }
  }
}
