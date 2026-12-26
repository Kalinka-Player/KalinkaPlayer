#pragma once

#include "FirImpulse.h"
#include "FirRoomCorrection.h"

#include <list>
#include <map>
#include <mutex>

struct FirVariant {
  unsigned sourceRate;
  double automaticPreampDb;
  std::shared_ptr<FirRoomCorrection> filter;
  // 257 log-spaced magnitudes from 20 Hz to min(20 kHz, Nyquist).
  // Mono or identical stereo uses the left response for both channels.
  std::array<std::vector<float>, 2> responseDb;
};

/// @brief Selects and prepares a room impulse for the PCM presentation rate.
class FirFilterBank {
public:
  std::string name;
  void add(FirImpulse impulse);
  std::vector<unsigned> suppliedRates() const;
  /// Required input frames before a seek, allowing for conversion without
  /// preparing a new filter or evicting one in use.
  size_t historyBound(unsigned rate) const;
  std::shared_ptr<const FirVariant> at(unsigned rate) const;

private:
  std::map<unsigned, FirImpulse> originals;
  /// Called with mutex held and at least one impulse installed.
  const FirImpulse &closest(unsigned rate) const;
  // Only used at setup or when reading settings, never in the audio sample
  // loop.
  mutable std::mutex mutex;
  mutable std::list<std::pair<unsigned, std::shared_ptr<const FirVariant>>>
      recent;
};
