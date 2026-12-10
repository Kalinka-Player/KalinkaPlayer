#include "dsp/output/LevelMeter.h"

#include <algorithm>
#include <cmath>

namespace {
constexpr std::chrono::seconds kStale{1};
/// Windows per spectrum: its ~85 ms span outlasts the 20 ms between.
constexpr unsigned kSpectrumEvery = 2;

std::chrono::microseconds framesToTime(long frames, unsigned rate) {
  return std::chrono::microseconds(frames * 1'000'000LL / long(rate));
}
} // namespace

LevelMeter::LevelMeter() : timed(kTimed) { untimed.reserve(kUntimed); }

void LevelMeter::enable(bool on, bool spectrum) {
  {
    std::lock_guard lock(mutex);
    this->on.store(on);
    spectrumOn.store(on && spectrum);
    generation.fetch_add(1);
    if (!on)
      first = count = 0;
  }
  switched.notify_all();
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
  if (untimed.size() == kUntimed)
    untimed.erase(untimed.begin());
  untimed.push_back({window, measured});
  restart();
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
    timed[(first + count++) % kTimed] = {pending.window, heardAt};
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
    auto &[window, heardAt] = timed[(first + i) % kTimed];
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
  std::vector<LevelWindow> heard;
  std::lock_guard lock(mutex);
  while (count && timed[first].heardAt <= at) {
    if (timed[first].heardAt >= at - kStale)
      heard.push_back(timed[first].window);
    first = (first + 1) % kTimed;
    --count;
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
