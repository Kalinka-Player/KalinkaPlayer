#pragma once

#include "dsp/output/PlanarPcm.h"

#include <array>
#include <optional>
#include <string_view>
#include <vector>

inline constexpr char kSubwooferEnabled[] = "output.subwoofer";
inline constexpr char kSubwooferMap[] = "output.channel_map";
inline constexpr char kSubwooferCutoff[] = "output.crossover_hz";
inline constexpr char kDefaultSpeakerMap[] = "L R";
inline constexpr unsigned kDefaultCrossoverHz = 80;

/// One entry per physical PCM output. Unassigned outputs carry digital silence.
struct SpeakerMap {
  unsigned channels = 3;
  std::array<unsigned, 3> destinations{0, 1, 2};

  static constexpr unsigned unassigned = kPlanarChannels;

  /// Two-channel maps contain L and R. Wider layouts reserve a SUB output.
  static SpeakerMap parse(std::string_view text);
  /// Keep assignments that fit when the device width or speaker count changes.
  SpeakerMap
  forOutput(bool subwoofer,
            const std::optional<std::vector<unsigned>> &widths) const;
};
