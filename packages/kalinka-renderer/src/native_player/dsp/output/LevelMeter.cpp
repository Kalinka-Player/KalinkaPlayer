#include "dsp/output/LevelMeter.h"
#include "dsp/output/DsdMeterAnalyzer.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <utility>
#if defined(__aarch64__)
#include <arm_neon.h>
#endif

namespace {
constexpr std::chrono::seconds kStale{1};
/// Windows per spectrum: its ~85 ms span outlasts the 20 ms between.
constexpr unsigned kSpectrumEvery = 2;

std::chrono::microseconds framesToTime(long frames, unsigned rate) {
  return std::chrono::microseconds(frames * 1'000'000LL / long(rate));
}
} // namespace

/// Exchanges whole windows under the lock so FFTs run outside it.
struct LevelMeter::DsdQueue {
  const StreamAudioFormat format;
  const size_t frames;
  const size_t stride;
  const size_t packedStride;
  struct Slot {
    std::span<uint8_t> bytes;
    uint64_t id = 0;
  };
  std::array<Slot, kTimed> slots;
  std::unique_ptr<uint8_t[]> storage;
  // Reuse the hot buffers even when the device queue is short.
  std::vector<std::span<uint8_t>> available;
  std::span<uint8_t> reading, writing;
  size_t filled = 0;

  // Reporting thread only.
  std::optional<DsdMeterAnalyzer> analyzer;
  uint64_t last = 0;
  bool spectrum = false;
  unsigned since = 0;
  std::optional<SpectrumBands> latest;

  explicit DsdQueue(const StreamAudioFormat &f)
      : format(f), frames(size_t(f.sampleRate) * kWindow.count() / 1000),
        stride(sampleSize(f.sampleFormat) * f.channels),
        packedStride(isDop(f.sampleFormat) ? 2 * f.channels : stride) {
    const size_t size = frames * packedStride;
    storage = std::make_unique_for_overwrite<uint8_t[]>((kTimed + 2) * size);
    available.reserve(kTimed);
    for (size_t i = 0; i < kTimed; ++i)
      available.emplace_back(storage.get() + i * size, size);
    reading = {storage.get() + kTimed * size, size};
    writing = {storage.get() + (kTimed + 1) * size, size};
  }

  /// Keep only the two payload bytes per DoP sample in the analysis queue.
  void append(const uint8_t *src, size_t n) {
    auto *dst = writing.data() + filled * packedStride;
    filled += n;
    if (stride == packedStride) {
      std::memcpy(dst, src, n * stride);
      return;
    }
    const size_t width = sampleSize(format.sampleFormat);
    const size_t offset = format.sampleFormat == DOP32_LE;
    size_t samples = n * format.channels;
#if defined(__aarch64__)
    if (width == 4) {
      for (; samples >= 8; samples -= 8, src += 32, dst += 16) {
        const auto first = vreinterpretq_u32_u8(vld1q_u8(src));
        const auto second = vreinterpretq_u32_u8(vld1q_u8(src + 16));
        const auto payload =
            offset ? vshrn_high_n_u32(vshrn_n_u32(first, 8), second, 8)
                   : vmovn_high_u32(vmovn_u32(first), second);
        vst1q_u8(dst, vreinterpretq_u8_u16(payload));
      }
    }
#endif
    for (; samples; --samples, src += width, dst += 2)
      std::memcpy(dst, src + offset, 2);
  }

  void publish(uint64_t id) {
    auto &slot = slots[id % kTimed];
    slot.id = id;
    std::swap(slot.bytes, writing);
    if (writing.empty()) {
      writing = available.back();
      available.pop_back();
    }
    filled = 0;
  }

  bool claim(uint64_t id) {
    auto &slot = slots[id % kTimed];
    if (slot.id != id || slot.bytes.empty())
      return false;
    available.push_back(reading);
    reading = std::exchange(slot.bytes, {});
    return true;
  }

  void interrupt(uint64_t &id) {
    filled = 0;
    ++id; // A gap in the sequence resets both analysis histories.
  }

  void analyse(LevelWindow &window, uint64_t id, bool withSpectrum) {
    if (!analyzer) {
      auto packed = format;
      if (isDop(packed.sampleFormat)) {
        packed.sampleFormat = DSD_U16_LE;
        packed.bitsPerSample = 1;
      }
      analyzer.emplace(packed, withSpectrum);
    } else {
      if (last + 1 != id) {
        analyzer->reset();
        since = 0;
      }
      if (spectrum != withSpectrum) {
        analyzer->enableSpectrum(withSpectrum);
        since = 0;
        latest.reset();
      }
    }
    spectrum = withSpectrum;
    last = id;
    analyzer->feed(reading);
    window.rms = analyzer->rms();
    if (spectrum) {
      if (since++ % kSpectrumEvery == 0)
        latest = analyzer->spectrum();
      window.spectrum = latest;
    }
  }
};

LevelMeter::LevelMeter() : timed(kTimed) { untimed.reserve(kUntimed); }

void LevelMeter::enable(bool on, bool spectrum) {
  {
    std::lock_guard lock(mutex);
    spectrumOn.store(on && spectrum);
    // A spectrum listener joining or leaving must not interrupt VU playback.
    if (on && dsd)
      return;
    this->on.store(on);
    generation.fetch_add(1);
    if (!on)
      first = count = 0;
    prepareDsd();
  }
  switched.notify_all();
}

void LevelMeter::prepareDsd() {
  dsd.reset();
  if (enabled() && DsdMeterAnalyzer::supports(output)) {
    try {
      dsd = std::make_shared<DsdQueue>(output);
    } catch (const std::bad_alloc &) {
      // The display must never prevent opening the device.
    }
  }
}

void LevelMeter::setOutputFormat(const StreamAudioFormat &format) {
  if (!isDsd(format.sampleFormat) && !isDsd(output.sampleFormat))
    return;
  analysing = false;
  rate = 0;
  forgetUnheard();
  std::lock_guard lock(mutex);
  output = format;
  prepareDsd();
}

void LevelMeter::pauseDsd() {
  std::lock_guard lock(mutex);
  if (dsd)
    dsd->interrupt(dsdId);
}

void LevelMeter::measureDsd(const void *data, size_t frames) {
  if (!enabled() || !frames)
    return;
  std::lock_guard lock(mutex);
  if (!dsd)
    return;
  if (const auto now = generation.load(); now != measuredGeneration) {
    measuredGeneration = now;
    untimed.clear();
  }
  const auto *source = static_cast<const uint8_t *>(data);
  while (frames) {
    const size_t n = std::min(frames, dsd->frames - dsd->filled);
    dsd->append(source, n);
    measured += n;
    frames -= n;
    source += n * dsd->stride;
    if (dsd->filled == dsd->frames) {
      dsd->publish(++dsdId);
      enqueue(LevelWindow{.length = kWindow}, dsdId);
    }
  }
}

bool LevelMeter::ready(unsigned rate) {
  if (!enabled() || rate == 0)
    return false;
  bool fresh = false;
  if (const auto now = generation.load(); now != measuredGeneration) {
    measuredGeneration = now;
    untimed.clear();
    restart();
    fresh = true;
  }
  if (rate != this->rate) {
    if (inWindow)
      close();
    this->rate = rate;
    windowFrames = std::max<size_t>(1, size_t(rate) * kWindow.count() / 1000);
    fresh = true;
  }
  if (fresh) {
    analysing = spectrumOn.load();
    sinceAnalysis = 0;
    if (analysing)
      analyzer.reset(rate);
  }
  return true;
}

void LevelMeter::restart() {
  inWindow = 0;
  peak = {};
  squares = {};
}

void LevelMeter::accumulate(unsigned channel, const double *samples,
                            size_t frames, double gain) {
  double high = 0, sum = 0;
  for (size_t i = 0; i < frames; ++i) {
    const double sample = samples[i];
    high = std::max(high, std::abs(sample));
    sum += sample * sample;
  }
  peak[channel] = std::max(peak[channel], high * std::abs(gain));
  squares[channel] += sum * gain * gain;
}

void LevelMeter::close() {
  LevelWindow window{.length = framesToTime(long(inWindow), rate)};
  for (unsigned ch = 0; ch < 2; ++ch) {
    window.peak[ch] = float(peak[ch]);
    window.rms[ch] = float(std::sqrt(squares[ch] / double(inWindow)));
  }
  if (analysing) {
    if (sinceAnalysis++ % kSpectrumEvery == 0)
      latest = analyzer.analyse();
    window.spectrum = latest;
  }
  enqueue(window);
  restart();
}

void LevelMeter::enqueue(LevelWindow window, uint64_t id) {
  if (untimed.size() == kUntimed)
    untimed.erase(untimed.begin());
  untimed.push_back({window, measured, id});
}

void LevelMeter::measure(const double *left, const double *right, size_t frames,
                         unsigned rate, double gain) {
  if (!ready(rate))
    return;
  for (size_t at = 0; at < frames;) {
    const size_t n = std::min(frames - at, windowFrames - inWindow);
    accumulate(0, left + at, n, gain);
    accumulate(1, right + at, n, gain);
    if (analysing)
      analyzer.feed(left + at, right + at, n, gain);
    inWindow += n;
    measured += n;
    at += n;
    if (inWindow == windowFrames)
      close();
  }
}

void LevelMeter::measure(const uint8_t *data, AudioSampleFormat format,
                         unsigned channels, size_t frames, unsigned rate,
                         double gain) {
  if (channels == 0 || channels > kPlanarChannels || isDsd(format) ||
      !ready(rate))
    return;
  const size_t frameBytes = sampleSize(format) * channels;
  double *const *planes = planar.planes();
  for (size_t at = 0; at < frames;) {
    const size_t n = std::min(frames - at, kPlanarFrames);
    readPlanar(data + at * frameBytes, format, channels, n, planes);
    measure(planes[0], planes[channels > 1 ? 1 : 0], n, rate, gain);
    at += n;
  }
}

void LevelMeter::written(long delay, unsigned rate, Clock::time_point now) {
  if (untimed.empty() || rate == 0)
    return;
  std::unique_lock lock(mutex);
  // Stopped, and maybe started again, since these were measured.
  if (generation.load() != measuredGeneration) {
    untimed.clear();
    return;
  }
  const bool waited = count == 0;
  for (const auto &pending : untimed) {
    const long after = long(measured - pending.end);
    const auto heardAt = now + framesToTime(delay - after, rate);
    if (count == kTimed) {
      first = (first + 1) % kTimed;
      --count;
    }
    timed[(first + count++) % kTimed] = {pending.window, heardAt,
                                         pending.dsdId};
  }
  untimed.clear();
  lock.unlock();
  // take() waits while nothing is timed.
  if (waited)
    switched.notify_all();
}

void LevelMeter::forgetUnheard() {
  untimed.clear();
  restart();
  if (analysing) {
    analyzer.reset(rate);
    sinceAnalysis = 0;
  }
}

void LevelMeter::drop(Clock::time_point now) {
  forgetUnheard();
  std::lock_guard lock(mutex);
  if (dsd)
    dsd->interrupt(dsdId);
  while (count && timed[(first + count - 1) % kTimed].heardAt > now)
    --count;
}

void LevelMeter::fadeOut(long delay, long length, unsigned rate,
                         Clock::time_point now) {
  forgetUnheard();
  if (rate == 0)
    return;
  // In microseconds, as windows are timed, from the fade's start; its gain
  // falls from 1 to 0 over span.
  using Micros = std::chrono::duration<double, std::micro>;
  const auto start = now + framesToTime(delay, rate);
  const double span = 1e6 * double(std::max(1L, length)) / double(rate);
  const auto fallen = [span](double t) {
    return 1.0 - std::clamp(t / span, 0.0, 1.0);
  };
  std::lock_guard lock(mutex);
  for (size_t i = 0; i < count; ++i) {
    auto &[window, heardAt, id] = timed[(first + i) % kTimed];
    double end = Micros(heardAt - start).count();
    if (end <= 0)
      continue;
    const double begin = end - Micros(window.length).count();
    if (begin >= span) {
      // Silent from here on, as after a drop.
      count = i;
      break;
    }
    if (end > span) {
      // It ends with the fade: the silence after may be dropped unheard.
      const auto cut = std::chrono::microseconds(std::llround(end - span));
      window.length -= cut;
      heardAt -= cut;
      end = Micros(heardAt - start).count();
    }
    // The loudest the window can be is at its start; its power is the mean
    // square of the gain over it, (1 - t/span)² within the fade.
    const double steady = std::max(0.0, std::min(end, 0.0) - begin);
    const double fading =
        span * (std::pow(fallen(begin), 3) - std::pow(fallen(end), 3)) / 3;
    const double power = end > begin ? (steady + fading) / (end - begin)
                                     : std::pow(fallen(begin), 2);
    for (unsigned ch = 0; ch < 2; ++ch) {
      window.peak[ch] *= float(fallen(begin));
      window.rms[ch] *= float(std::sqrt(power));
    }
  }
}

std::vector<LevelWindow> LevelMeter::heardBy(Clock::time_point at) {
  std::lock_guard reportLock(reporting);
  std::vector<LevelWindow> heard;
  std::unique_lock lock(mutex);
  while (count && timed[first].heardAt <= at) {
    auto entry = timed[first];
    first = (first + 1) % kTimed;
    --count;
    if (entry.heardAt < at - kStale)
      continue;
    if (entry.dsdId) {
      auto queue = dsd;
      if (!queue)
        continue;
      if (!queue->claim(entry.dsdId))
        continue;
      const bool withSpectrum = spectrumOn.load();
      lock.unlock();
      try {
        queue->analyse(entry.window, entry.dsdId, withSpectrum);
      } catch (const std::bad_alloc &) {
        lock.lock();
        if (queue == dsd)
          dsd.reset();
        continue;
      }
      lock.lock();
      if (queue != dsd)
        return {};
    }
    heard.push_back(entry.window);
  }
  return heard;
}

std::vector<LevelWindow> LevelMeter::take(std::stop_token token,
                                          std::chrono::milliseconds interval,
                                          std::chrono::milliseconds lead) {
  {
    std::unique_lock lock(mutex);
    switched.wait(lock, token, [this] { return enabled() && count > 0; });
    switched.wait_for(lock, token, interval, [] { return false; });
  }
  if (token.stop_requested())
    return {};
  return heardBy(Clock::now() + lead);
}
