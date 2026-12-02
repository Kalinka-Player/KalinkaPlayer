#pragma once

#include "dsp/peq/RoomEq.h"

/// A fourth-order Linkwitz–Riley crossover on the corrected stereo signal.
class Subwoofer {
public:
  explicit Subwoofer(unsigned cutoffHz);
  const unsigned cutoffHz;

  /// Starts with silent history for a new playback position or rate.
  void reset(unsigned rate);
  /// Replaces L and R with high-passed mains and writes low-passed mono to
  /// plane 2.
  void split(double *const *planes, size_t frames);

private:
  struct Branch {
    peq::Cascade cascade;
    std::array<peq::State, 2> history{};
  };
  Branch mains, bass;
};
