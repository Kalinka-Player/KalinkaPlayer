#pragma once

/// Why a DSD source is refused while `output.dsd_mode` is "disabled".
inline constexpr char DSD_DISABLED_ERROR[] =
    "DSD playback is disabled in renderer settings";
/// Why a DSD track that does not play natively is refused under direct output,
/// which converts nothing.
inline constexpr char DSD_DIRECT_ERROR[] =
    "Direct output plays DSD only as native DSD or DoP";
/// Why DSD is refused while anything could alter its level: a volume set
/// anywhere but Fixed output, or a mixer left below full.
inline constexpr char DSD_FIXED_VOLUME_ERROR[] =
    "DSD needs Volume control set to Fixed output, with the card's mixer at "
    "100%";
/// Follows a refusal of native DSD where the output takes the PCM rate DoP
/// needs. Only the listener can tell whether the DAC decodes it.
inline constexpr char DSD_TRY_DOP[] =
    ". If your DAC supports DoP, set DSD output to DoP";
/// Why DSD is refused on an output that is not the card itself.
inline constexpr char DSD_SHARED_OUTPUT_ERROR[] =
    "DSD needs an output device marked (direct)";
