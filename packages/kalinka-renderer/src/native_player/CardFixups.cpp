#include "CardFixups.h"

namespace {

// What a HiFiBerry on a Pi needed for its first notes to be heard.
constexpr unsigned kSyncWaitMs = 500;

// The card's id and driver start with these; an empty one is any.
struct KnownCard {
  std::string_view id;
  std::string_view driver;
  CardFixups fixups;
};

// First match wins.
constexpr KnownCard kKnownCards[] = {
    {"sndrpihifiberry", "", {kSyncWaitMs, false, "HiFiBerry boards"}},
    // The Pi kernel's I2S machine drivers, and the cards named snd_rpi_*.
    {"", "RPi-", {kSyncWaitMs, false, "audio boards on a Raspberry Pi"}},
    {"sndrpi", "", {kSyncWaitMs, false, "audio boards on a Raspberry Pi"}},
    {"", "USB-Audio", {0, false, "USB audio devices"}},
    {"", "HDA-Intel", {0, false, "built-in sound cards"}},
    // The card it plays through is not known, so the wait stays.
    {"pipewire", "", {kSyncWaitMs, true, "PipeWire"}},
};

}  // namespace

CardFixups cardFixups(const std::optional<AlsaCard> &card) {
  if (card) {
    for (const KnownCard &known : kKnownCards) {
      if (card->id.starts_with(known.id) &&
          card->driver.starts_with(known.driver))
        return known.fixups;
    }
    if (card->bus == "usb")
      return {0, false, "USB audio devices"};
    if (card->bus == "pci")
      return {0, false, "PCI sound cards"};
  }
  return {kSyncWaitMs, false, "outputs Kalinka does not recognise"};
}
