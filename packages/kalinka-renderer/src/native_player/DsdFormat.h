#pragma once

#include "AudioInfo.h"
#include "DsdRefusals.h"
#include <alsa/asoundlib.h>
#include <span>
#include <vector>

struct OutputCapabilities {
  DeviceAccess access = DeviceAccess::Unknown;
  /// Why the device could not be opened; set only when access is Unknown.
  std::string error;
  std::vector<StreamAudioFormat> formats;
};

snd_pcm_format_t alsaFormat(AudioSampleFormat format);
/// Whether @p mode is one of the `output.dsd_mode` setting's values.
bool isDsdMode(const std::string &mode);
/// Probes the configured PCM width, and mono/DSD transports in stereo mode.
/// A busy device reuses the last successful probe for that device and width.
OutputCapabilities probeOutput(const std::string &device,
                               unsigned pcmChannels = kPcmDeviceChannels);
unsigned dsdBitsPerFrame(AudioSampleFormat format);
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
// Input is interleaved, chronological, MSB-first DSD bytes. A final partial
// transport frame is filled with the DSD silence pattern, never PCM zeros.
// DSD_U8 and DSD_RAW hand the input back as it came, without a copy.
std::vector<uint8_t> packDsd(std::vector<uint8_t> input, unsigned channels,
                             AudioSampleFormat format, uint64_t firstFrame);
// The emitter owns the marker clock, including silence during a pause and
// source changes. Updates only marker/padding bytes, never the DSD payload.
void stampDopMarkers(std::span<uint8_t> output, unsigned channels,
                     AudioSampleFormat format, uint64_t &frame);
