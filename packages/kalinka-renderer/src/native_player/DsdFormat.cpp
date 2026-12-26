#include "DsdFormat.h"
#include "PlaybackPcm.h"
#include "dsp/dsd/DsdPcmRate.h"

#include <algorithm>
#include <array>
#include <cerrno>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <set>
#include <stdexcept>
#include <utility>

snd_pcm_format_t alsaFormat(AudioSampleFormat f) {
  switch (f) {
  case PCM16_LE:
    return SND_PCM_FORMAT_S16_LE;
  case PCM24_LE:
  case DOP24_LE:
    return SND_PCM_FORMAT_S24_LE;
  case PCM24_3LE:
  case DOP24_3LE:
    return SND_PCM_FORMAT_S24_3LE;
  case PCM32_LE:
  case DOP32_LE:
    return SND_PCM_FORMAT_S32_LE;
  case PCM_FLOAT32_LE:
    return SND_PCM_FORMAT_FLOAT_LE;
  case PCM_FLOAT64_LE:
    return SND_PCM_FORMAT_FLOAT64_LE;
  case DSD_U8:
    return SND_PCM_FORMAT_DSD_U8;
  case DSD_U16_LE:
    return SND_PCM_FORMAT_DSD_U16_LE;
  case DSD_U32_LE:
    return SND_PCM_FORMAT_DSD_U32_LE;
  case DSD_U16_BE:
    return SND_PCM_FORMAT_DSD_U16_BE;
  case DSD_U32_BE:
    return SND_PCM_FORMAT_DSD_U32_BE;
  case DSD_RAW:
    break;
  }
  return SND_PCM_FORMAT_UNKNOWN;
}

bool isDsdMode(const std::string &mode) {
  return mode == "disabled" || mode == "auto" || mode == "native" ||
         mode == "dop" || mode == "pcm";
}

namespace {

constexpr std::array kProbedRates{
    8000u,   11025u,  12000u,  16000u,   22050u,   24000u,   32000u,  44100u,
    48000u,  64000u,  88200u,  96000u,   176400u,  192000u,  352800u, 384000u,
    705600u, 768000u, 1411200u, 1536000u, 2822400u, 3072000u};

/// Empty when the device does not open.
std::vector<unsigned> resampledRates(const std::string &device) {
  // SND_PCM_NO_AUTO_RESAMPLE cannot be undone on an open handle.
  const auto opened = openPlayback(device, SND_PCM_NONBLOCK);
  if (!opened)
    return {};
  const std::unique_ptr<snd_pcm_t, decltype(&snd_pcm_close)> pcm(
      opened->handle, snd_pcm_close);
  snd_pcm_hw_params_t *params;
  snd_pcm_hw_params_alloca(&params);
  std::vector<unsigned> rates;
  for (const unsigned rate : kProbedRates)
    if (snd_pcm_hw_params_any(pcm.get(), params) >= 0 &&
        snd_pcm_hw_params_set_rate_resample(pcm.get(), params, 1) >= 0 &&
        snd_pcm_hw_params_set_rate(pcm.get(), params, rate, 0) >= 0)
      rates.push_back(rate);
  return rates;
}

} // namespace

std::span<const unsigned> pcmProbeRates() { return kProbedRates; }

std::vector<unsigned> pcmRates(std::span<const StreamAudioFormat> formats) {
  std::set<unsigned> rates;
  for (const auto &format : formats)
    if (!isDsd(format.sampleFormat))
      rates.insert(format.sampleRate);
  return {rates.begin(), rates.end()};
}

OutputCapabilities probeOutput(const std::string &device,
                               unsigned pcmChannels) {
  static std::mutex mutex;
  static std::map<std::pair<std::string, unsigned>, OutputCapabilities> cache;
  const auto key = std::pair{device, pcmChannels};
  std::lock_guard lock(mutex);
  const auto opened =
      openPlayback(device, SND_PCM_NONBLOCK | SND_PCM_NO_AUTO_RESAMPLE |
                               SND_PCM_NO_AUTO_FORMAT |
                               SND_PCM_NO_AUTO_CHANNELS);
  if (!opened) {
    if (opened.error() == -EBUSY && cache.contains(key))
      return cache.at(key);
    return {DeviceAccess::Unknown, openFailure(device, opened.error()), {}};
  }
  snd_pcm_t *pcm = opened->handle;
  OutputCapabilities result;
  result.access = opened->access;
  snd_pcm_hw_params_t *params;
  snd_pcm_hw_params_alloca(&params);
  for (auto format : {PCM16_LE, PCM24_LE, PCM24_3LE, PCM32_LE, PCM_FLOAT32_LE,
                      PCM_FLOAT64_LE, DSD_U8, DSD_U16_LE, DSD_U32_LE,
                      DSD_U16_BE, DSD_U32_BE}) {
    if (isDsd(format) &&
        (result.access != DeviceAccess::Exclusive || pcmChannels > 2))
      continue;
    for (unsigned channels = pcmChannels == 2 ? 1 : pcmChannels;
         channels <= pcmChannels; ++channels) {
      for (unsigned rate : kProbedRates) {
        if (snd_pcm_hw_params_any(pcm, params) < 0 ||
            snd_pcm_hw_params_set_rate_resample(pcm, params, 0) < 0 ||
            snd_pcm_hw_params_set_access(pcm, params,
                                         SND_PCM_ACCESS_MMAP_INTERLEAVED) < 0 ||
            snd_pcm_hw_params_set_channels(pcm, params, channels) < 0 ||
            snd_pcm_hw_params_set_format(pcm, params, alsaFormat(format)) < 0 ||
            snd_pcm_hw_params_set_rate(pcm, params, rate, 0) < 0)
          continue;
        const int significant = opened->significantBits(params);
        result.formats.push_back(
            {rate, channels,
             isDsd(format) ? 1u
                           : static_cast<unsigned>(std::max(0, significant)),
             format, isDsd(format) ? rate * dsdBitsPerFrame(format) : 0});
      }
    }
  }
  snd_pcm_close(pcm);
  result.acceptedRates = pcmRates(result.formats);
  // Only a card opened directly never resamples.
  if (result.access != DeviceAccess::Exclusive)
    if (auto rates = resampledRates(device); !rates.empty())
      result.acceptedRates = std::move(rates);
  cache[key] = result;
  return result;
}

namespace {

std::optional<StreamAudioFormat> dopFormat(const OutputCapabilities &caps,
                                           unsigned rate, unsigned channels) {
  if (rate % 16 != 0)
    return std::nullopt;
  for (auto format : caps.formats) {
    if (format.channels != channels || format.bitsPerSample < 24 ||
        format.sampleRate != rate / 16)
      continue;
    switch (format.sampleFormat) {
    case PCM24_LE:
      format.sampleFormat = DOP24_LE;
      break;
    case PCM24_3LE:
      format.sampleFormat = DOP24_3LE;
      break;
    case PCM32_LE:
      format.sampleFormat = DOP32_LE;
      break;
    default:
      continue;
    }
    format.dsdSampleRate = rate;
    return format;
  }
  return std::nullopt;
}

std::optional<StreamAudioFormat> nativeFormat(const OutputCapabilities &caps,
                                              unsigned rate,
                                              unsigned channels) {
  for (const auto &f : caps.formats)
    if (f.channels == channels && isDsd(f.sampleFormat) &&
        f.dsdSampleRate == rate)
      return f;
  return std::nullopt;
}

} // namespace

std::vector<unsigned> dsdRates(const OutputCapabilities &caps,
                               const std::string &mode) {
  std::vector<unsigned> rates;
  if (caps.access != DeviceAccess::Exclusive || mode == "disabled" ||
      mode == "pcm")
    return rates;
  const auto format = mode == "dop" ? dopFormat : nativeFormat;
  for (unsigned multiple = 64; multiple <= 1024; multiple *= 2)
    for (const unsigned base : {44100u, 48000u})
      if (format(caps, base * multiple, 2))
        rates.push_back(base * multiple);
  return rates;
}

StreamAudioFormat chooseDsdOutput(const OutputCapabilities &caps,
                                  const std::string &mode, unsigned rate,
                                  unsigned channels) {
  if (mode == "disabled")
    throw std::runtime_error(DSD_DISABLED_ERROR);
  if (!isDsdMode(mode) || mode == "auto")
    throw std::runtime_error("Invalid DSD output mode");
  // Raw for the DSP stage to convert, which cannot cross into the other family.
  if (mode == "pcm") {
    if (!dsdPcmRate(rate, caps.formats))
      throw std::runtime_error("This output cannot play " + dsdRateName(rate) +
                               " as PCM: it takes none of " +
                               dsdPcmRatesText(rate));
    return {rate / 8, channels, 1, DSD_RAW, rate};
  }
  if (caps.access == DeviceAccess::Shared)
    throw std::runtime_error(DSD_SHARED_OUTPUT_ERROR);
  if (caps.access != DeviceAccess::Exclusive)
    throw std::runtime_error("Output device unavailable: " + caps.error);
  const auto dop = dopFormat(caps, rate, channels);
  const auto refused = "This output cannot play " + dsdRateName(rate) +
                       (channels == 1 ? " mono" : " stereo") + " as ";
  if (mode == "dop") {
    if (dop)
      return *dop;
    throw std::runtime_error(refused + "DoP");
  }
  if (const auto native = nativeFormat(caps, rate, channels))
    return *native;
  throw std::runtime_error(refused + "native DSD" + (dop ? DSD_TRY_DOP : ""));
}

StreamAudioFormat
chooseAutomaticDsdOutput(const OutputCapabilities &native,
                         std::span<const StreamAudioFormat> converted,
                         bool nativeAllowed, unsigned rate, unsigned channels) {
  if (nativeAllowed) {
    try {
      return chooseDsdOutput(native, "native", rate, channels);
    } catch (const std::runtime_error &) {
      // Converted, as the listener asked for whatever plays.
    }
  }
  return chooseDsdOutput(
      {.formats = std::vector(converted.begin(), converted.end())}, "pcm",
      rate, channels);
}

StreamAudioFormat chooseDirectDsdOutput(const OutputCapabilities &native,
                                        bool nativeAllowed, unsigned rate,
                                        unsigned channels) {
  const auto refusal = [](const std::string &reason) {
    return std::runtime_error(std::string(DSD_DIRECT_ERROR) + ": " + reason);
  };
  const auto format = [&] {
    try {
      return chooseDsdOutput(native, "native", rate, channels);
    } catch (const std::runtime_error &e) {
      throw refusal(e.what());
    }
  }();
  if (!nativeAllowed)
    throw refusal(DSD_FIXED_VOLUME_ERROR);
  return format;
}
