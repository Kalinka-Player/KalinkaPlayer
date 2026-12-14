#pragma once

#include <optional>
#include <string_view>

#include "AlsaDeviceEnumeration.h"

/**
 * @brief What an output needs around a format change unless told otherwise.
 *
 * An I2S board on a Raspberry Pi drops the first audio while its clock syncs,
 * so the renderer waits before playing; PipeWire's ALSA plugin keeps the
 * format a stream was opened with, so it is reopened for a new one. Cards are
 * looked up by id and driver in a table that grows from reports. One the table
 * lacks is judged by its bus, USB and PCI starting at once; anything else
 * keeps the wait, as a missing one clips the start of a track.
 */
struct CardFixups {
  /// How long to wait after the card takes a format, before playing.
  unsigned delayMs = 0;
  /// Whether to close and reopen the device for a new format.
  bool reopen = false;
  /// Whom the values were chosen for, as a settings page names them:
  /// "USB audio devices".
  std::string_view chosenFor;

  bool operator==(const CardFixups &) const = default;
};

/// The fixups for @p card; nullopt is an output whose card cannot be told.
CardFixups cardFixups(const std::optional<AlsaCard> &card);
