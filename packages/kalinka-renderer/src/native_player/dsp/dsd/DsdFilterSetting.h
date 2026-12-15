#pragma once

#include "dsp/dsd/DsdOptions.h"

#include <optional>
#include <string>

/**
 * @brief The filter `dsd.filter` @p setting asks for; none for `auto`.
 * @throws std::invalid_argument for anything that is not one of its values.
 */
std::optional<DsdFilter> dsdFilterSetting(const std::string &setting);

/// The filter `auto` picks for DSD at @p dsdRate: 30 kHz for DSD64, 50 kHz
/// above.
DsdFilter automaticDsdFilter(unsigned dsdRate);

/// @p filter for a listener: "30 kHz filter".
std::string dsdFilterText(DsdFilter filter);
