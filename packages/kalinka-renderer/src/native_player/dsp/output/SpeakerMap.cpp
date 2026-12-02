#include "dsp/output/SpeakerMap.h"

#include <algorithm>
#include <ranges>
#include <stdexcept>

SpeakerMap SpeakerMap::parse(std::string_view text) {
  SpeakerMap map;
  map.channels = 0;
  map.destinations.fill(unassigned);
  std::array<bool, 3> seen{};
  constexpr std::array<std::string_view, 3> names{"L", "R", "SUB"};
  for (const auto part : text | std::views::split(' ')) {
    if (part.empty())
      continue;
    const std::string_view token(part.begin(), part.end());
    if (map.channels == kPlanarChannels)
      throw std::invalid_argument("The channel map supports up to 8 outputs");
    if (token != "-") {
      const auto it = std::ranges::find(names, token);
      if (it == names.end() || seen[it - names.begin()])
        throw std::invalid_argument(
            "Use L, R and SUB once each, and - for unused outputs");
      const auto speaker = it - names.begin();
      seen[speaker] = true;
      map.destinations[speaker] = map.channels;
    }
    ++map.channels;
  }
  if (!seen[0] || !seen[1] || (map.channels > 2 && !seen[2]))
    throw std::invalid_argument(
        "Use L and R once, plus SUB for three or more outputs");
  return map;
}

SpeakerMap SpeakerMap::forOutput(
    bool subwoofer, const std::optional<std::vector<unsigned>> &widths) const {
  SpeakerMap result = *this;
  const unsigned speakers = subwoofer ? 3 : 2;
  result.channels = std::max(channels, speakers);
  if (widths && std::ranges::find(*widths, result.channels) == widths->end()) {
    // ALSA reports widths in increasing order. Prefer room for the saved jacks.
    for (const auto width : *widths) {
      if (width < speakers)
        continue;
      result.channels = width;
      if (width >= channels)
        break;
    }
  }
  const unsigned assigned = result.channels == 2 ? 2 : 3;
  if (assigned == 2)
    result.destinations[2] = unassigned;
  for (unsigned i = 0; i < assigned; ++i) {
    if (result.destinations[i] >= result.channels) {
      unsigned jack = 0;
      while (std::ranges::find(result.destinations, jack) !=
             result.destinations.end())
        ++jack;
      result.destinations[i] = jack;
    }
  }
  if (!subwoofer)
    result.destinations[2] = unassigned;
  return result;
}
