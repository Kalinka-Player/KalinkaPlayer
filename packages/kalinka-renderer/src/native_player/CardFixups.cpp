#include "CardFixups.h"

#include <algorithm>
#include <cctype>
#include <string>

namespace {

// What a HiFiBerry on a Pi needed for its first notes to be heard.
constexpr unsigned kSyncWaitMs = 500;

constexpr CardFixups kHdmi{kSyncWaitMs, false, "HDMI outputs"};
// A receiver on optical or coax locks to each new format as one on HDMI does.
constexpr CardFixups kSpdif{kSyncWaitMs, false, "S/PDIF outputs"};

// The PCM's name holds `pcm`, whatever its case, and the card's id and driver
// start with `id` and `driver`; an empty one is any, but one that is not
// needs a card.
struct KnownOutput {
  std::string_view pcm;
  std::string_view id;
  std::string_view driver;
  CardFixups fixups;
};

// First match wins: a card's HDMI ports are judged apart from the card.
constexpr KnownOutput kKnownOutputs[] = {
    {"hdmi", "", "", kHdmi},
    {"", "sndrpihifiberry", "", {kSyncWaitMs, false, "HiFiBerry boards"}},
    // The Pi kernel's I2S machine drivers, and the cards named snd_rpi_*.
    {"", "", "RPi-", {kSyncWaitMs, false, "audio boards on a Raspberry Pi"}},
    {"", "sndrpi", "", {kSyncWaitMs, false, "audio boards on a Raspberry Pi"}},
    // The Pi's HDMI PCM is named after its audio interface ("MAI PCM").
    {"", "", "vc4-hdmi", kHdmi},
    // After the boards, whose own S/PDIF PCMs are named "...-spdif-0".
    {"digital", "", "", kSpdif},
    {"iec958", "", "", kSpdif},
    {"spdif", "", "", kSpdif},
    {"", "", "USB-Audio", {0, false, "USB audio devices"}},
    {"", "", "HDA-Intel", {0, false, "built-in sound cards"}},
};

std::string lower(std::string_view text) {
  std::string out(text);
  std::ranges::transform(out, out.begin(),
                         [](unsigned char c) { return std::tolower(c); });
  return out;
}

bool matches(const KnownOutput &known, const AlsaOutput &output) {
  if (!lower(output.pcm).contains(known.pcm)) return false;
  if (known.id.empty() && known.driver.empty()) return true;
  return output.card && output.card->id.starts_with(known.id) &&
         output.card->driver.starts_with(known.driver);
}

}  // namespace

CardFixups cardFixups(const std::optional<AlsaOutput> &output) {
  if (!output)
    return {kSyncWaitMs, false, "outputs Kalinka could not open to identify"};
  // The card it plays through is not known, so the wait stays.
  if (output->soundServer == "pipewire")
    return {kSyncWaitMs, true, "PipeWire"};
  for (const KnownOutput &known : kKnownOutputs) {
    if (matches(known, *output)) return known.fixups;
  }
  if (output->card && output->card->bus == "usb")
    return {0, false, "USB audio devices"};
  if (output->card && output->card->bus == "pci")
    return {0, false, "PCI sound cards"};
  return {kSyncWaitMs, false, "outputs Kalinka does not recognise"};
}
