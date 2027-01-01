#pragma once

#include "AudioInfo.h"
#include "dsp/output/PlanarPcm.h"
#include "dsp/output/Spectrum.h"

#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <stop_token>
#include <vector>

/// One window of the output: left then right.
struct LevelWindow {
  /// Largest sample magnitude, or zero for DSD without sample peaks.
  std::array<float, 2> peak{};
  /// The root mean square, 1.0 being a full-scale square wave.
  std::array<float, 2> rms{};
  std::chrono::microseconds length{};
  /// The spectrum of what played up to the window's end, when asked for.
  std::optional<SpectrumBands> spectrum;

  bool operator==(const LevelWindow &) const = default;
};

/**
 * @brief The level of what plays, left and right, in windows of
 * kWindow, each handed over once the device is about to play it.
 *
 * The output stage measures PCM. For DSD the emitter copies packed frames
 * for analysis by the thread calling take(). The emitter reports the
 * device delay through written(), which times the windows measured since
 * the last write. A device that drops
 * what it holds drops the windows it carried (drop()), and one whose queue is
 * rewritten as a fade fades them (fadeOut()). Whoever reports the levels takes
 * the windows as they come due (take()).
 *
 * Asked to, it also takes the spectrum (SpectrumAnalyzer) every other window,
 * and each window carries the latest.
 *
 * Measuring costs one atomic load while nobody asks for levels.
 *
 * @note Only enable(), take() and heardBy() may run outside the audio thread.
 * The audio thread allocates only at setup. written() wakes take()
 * when it times the first windows since the last were handed over.
 */
class LevelMeter {
public:
  using Clock = std::chrono::steady_clock;
  /// How long a window lasts; a change of rate cuts the one in progress short.
  static constexpr std::chrono::milliseconds kWindow{10};

  LevelMeter();

  /// Starts or stops measuring, with the spectrum or without. Stopping
  /// forgets every window not yet taken, and starting begins a fresh window.
  void enable(bool on, bool spectrum = false);
  bool enabled() const { return on.load(std::memory_order_relaxed); }

  /**
   * @brief Measures @p frames of interleaved PCM: the first two channels as
   * left and right, a single one as both.
   * @param gain What the samples are scaled by first.
   */
  void measure(const uint8_t *data, AudioSampleFormat format, unsigned channels,
               size_t frames, unsigned rate, double gain = 1.0);
  /// Measures planar float64, full scale ±1.0; @p right may be @p left.
  void measure(const double *left, const double *right, size_t frames,
               unsigned rate, double gain = 1.0);

  /// On device setup, before measuring. DSD buffers exist only while watched.
  void setOutputFormat(const StreamAudioFormat &format);
  /// Captures whole native DSD or DoP frames for analysis on the reporting
  /// thread.
  void measureDsd(const void *data, size_t frames);
  /// Playback paused. Retain queued windows but resume after silence.
  void pauseDsd();

  /// Whether windows measured since the last written() wait to be timed.
  bool awaitsTiming() const {
    return !untimed.empty() && enabled() &&
           generation.load() == measuredGeneration;
  }
  /**
   * @brief The device, playing, holds @p delay frames at @p rate not yet
   * heard, the last of them the last frame measured: times every window
   * measured since the previous call. Until a device starts, what it holds
   * does not count down: call this once it plays.
   */
  void written(long delay, unsigned rate, Clock::time_point now = Clock::now());
  /// The device dropped what it held unheard, as of @p now: so do the windows,
  /// and the spectrum forgets what it heard of them.
  void drop(Clock::time_point now = Clock::now());
  /**
   * @brief What the device holds from @p delay frames at @p rate after
   * @p now was rewritten to fade linearly to silence over @p length frames,
   * and to stay silent: the windows heard then fade with it, the last of them
   * cut short where the fade ends, and those after are dropped.
   *
   * A window's spectrum is kept: it spans many windows, of which the fade is
   * the end of one or two. What comes next is measured after silence.
   */
  void fadeOut(long delay, long length, unsigned rate,
               Clock::time_point now = Clock::now());

  /// Every window heard by @p at, oldest first. None heard more than a second
  /// before it: they are no news to anyone.
  std::vector<LevelWindow> heardBy(Clock::time_point at);
  /**
   * @brief Waits until a window is timed to be heard, then @p interval, and
   * hands over every window heard by @p lead from then on: nothing playing,
   * it sleeps.
   * @return Nothing once @p token stops.
   */
  std::vector<LevelWindow> take(std::stop_token token,
                                std::chrono::milliseconds interval,
                                std::chrono::milliseconds lead);

private:
  struct Untimed {
    LevelWindow window;
    /// measured when the window closed.
    uint64_t end;
    uint64_t dsdId = 0;
  };
  struct Timed {
    LevelWindow window;
    Clock::time_point heardAt;
    uint64_t dsdId = 0;
  };
  /// Windows measured and not yet timed, at most: one device write's, or all
  /// a device holds before it starts, up to 2.56 s of them. Oldest
  /// overwritten first.
  static constexpr size_t kUntimed = 256;
  /// Windows timed and not yet taken, at most: oldest overwritten first.
  static constexpr size_t kTimed = 256;

  std::atomic<bool> on{false};
  std::atomic<bool> spectrumOn{false};
  /// Bumped by enable(); the audio thread starts afresh when it moves.
  std::atomic<uint64_t> generation{0};

  // The audio thread's own.
  uint64_t measuredGeneration = 0;
  unsigned rate = 0;
  size_t windowFrames = 0;
  size_t inWindow = 0;
  std::array<double, 2> peak{};
  std::array<double, 2> squares{};
  uint64_t measured = 0;
  std::vector<Untimed> untimed;
  PlanarScratch planar;
  /// spectrumOn, as of the generation measured.
  bool analysing = false;
  SpectrumAnalyzer analyzer;
  SpectrumBands latest{};
  unsigned sinceAnalysis = 0;

  struct DsdQueue;
  std::mutex reporting;
  std::mutex mutex;
  StreamAudioFormat output{};
  std::shared_ptr<DsdQueue> dsd;
  uint64_t dsdId = 0;
  std::condition_variable_any switched;
  /// Ring of kTimed, under mutex.
  std::vector<Timed> timed;
  size_t first = 0;
  size_t count = 0;

  /// Whether to measure at @p rate, settling the window first.
  bool ready(unsigned rate);
  void accumulate(unsigned channel, const double *samples, size_t frames,
                  double gain);
  void prepareDsd();
  void enqueue(LevelWindow window, uint64_t id = 0);
  void close();
  void restart();
  /// Forgets what is measured and not yet timed, the window under way, and
  /// what the spectrum heard: what comes next comes after silence.
  void forgetUnheard();
};
