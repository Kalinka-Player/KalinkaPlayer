#pragma once

#include "AudioInfo.h"
#include "DsdRefusals.h"
#include "DsdTransport.h"
#include <alsa/asoundlib.h>
#include <span>
#include <vector>

struct OutputCapabilities {
  DeviceAccess access = DeviceAccess::Unknown;
  /// Why the device could not be opened; set only when access is Unknown.
  std::string error;
  std::vector<StreamAudioFormat> formats;
  /// PCM rates the device opens at, with ALSA's resampling where it has any.
  std::vector<unsigned> acceptedRates;
};

/// The PCM sample rates among @p formats, ascending.
std::vector<unsigned> pcmRates(std::span<const StreamAudioFormat> formats);

/// Standard rates known to the PCM device probe, before device restrictions.
std::span<const unsigned> pcmProbeRates();

/// The rates at which stereo DSD leaves as DSD under `output.dsd_mode` @p mode
/// on an output that takes @p caps, ascending. Its volume is not considered.
std::vector<unsigned> dsdRates(const OutputCapabilities &caps,
                               const std::string &mode);

snd_pcm_format_t alsaFormat(AudioSampleFormat format);
/// Whether @p mode is one of the `output.dsd_mode` setting's values.
bool isDsdMode(const std::string &mode);
/// Probes the configured PCM width, and mono/DSD transports in stereo mode.
/// A busy device reuses the last successful probe for that device and width.
OutputCapabilities probeOutput(const std::string &device,
                               unsigned pcmChannels = kPcmDeviceChannels);
/**
 * @brief The transport DSD at @p rate leaves in under `output.dsd_mode`
 * @p mode, one of native, dop and pcm, on an output that takes @p caps.
 * @throws std::runtime_error, its message for the listener, when it cannot.
 */
StreamAudioFormat chooseDsdOutput(const OutputCapabilities &caps,
                                  const std::string &mode, unsigned rate,
                                  unsigned channels);
/**
 * @brief Automatic's transport: native DSD when the output takes @p rate so
 * and @p nativeAllowed, else DSD_RAW for the DSP stage to convert to a PCM
 * rate @p converted holds. Never DoP.
 * @param native What the output takes as itself.
 * @param nativeAllowed Whether native DSD may play: only at Fixed output
 * volume.
 * @throws std::runtime_error, its message for the listener, when it can
 * neither.
 */
StreamAudioFormat
chooseAutomaticDsdOutput(const OutputCapabilities &native,
                         std::span<const StreamAudioFormat> converted,
                         bool nativeAllowed, unsigned rate, unsigned channels);
/**
 * @brief Direct output's transport for Automatic and PCM: native DSD only,
 * since nothing may convert it.
 * @param native What the output takes as itself.
 * @param nativeAllowed Whether native DSD may play: only at Fixed output
 * volume.
 * @throws std::runtime_error, its message for the listener, when it cannot.
 * The volume is named only when the output takes @p rate natively, so the
 * listener is never sent to change a setting that would not help.
 */
StreamAudioFormat chooseDirectDsdOutput(const OutputCapabilities &native,
                                        bool nativeAllowed, unsigned rate,
                                        unsigned channels);
