#include "SignalPath.h"

#include <cmath>
#include <format>
#include <utility>

namespace {
unsigned significantBits(const StreamAudioFormat &format) {
  return format.bitsPerSample ? format.bitsPerSample
                              : unsigned(sampleBits(format.sampleFormat));
}

std::string described(const StreamAudioFormat &format) {
  return std::format("{}-bit {}", significantBits(format),
                     isFloat(format.sampleFormat) ? "float" : "integer");
}
} // namespace

namespace signal_step {
SignalStep toFloat(const StreamAudioFormat &from, std::string_view purpose) {
  std::string summary = "From " + described(from);
  if (!purpose.empty())
    summary += std::format(", {}", purpose);
  return {kFloat, "64-bit float", std::move(summary), true};
}

SignalStep monoOnBoth() {
  return {kChannels, "Mono on both channels",
          "Each sample copied to left and right"};
}

SignalStep dsdGain(double gain) {
  return {kDsdGain, "DSD gain",
          std::format("{:+.1f} dB", 20 * std::log10(gain))};
}

std::array<SignalStep, 2> toInteger(unsigned bits, unsigned room) {
  return {
      {{kDither, "Dither", std::format("TPDF at {} bits", bits)},
       {kInteger, "Back to integer",
        std::format("64-bit float rounded to {}-bit{}", bits,
                    room > bits ? std::format(", zero-padded to {}-bit", room)
                                : "")}}};
}

SignalStep zeroPadding(unsigned bits, unsigned room) {
  return {kZeroPadding, "Zero-padding",
          std::format("{}-bit into {}-bit", bits, room), true};
}

std::optional<SignalStep> container(const StreamAudioFormat &from,
                                    const StreamAudioFormat &to) {
  if (from.sampleFormat == to.sampleFormat || isFloat(from.sampleFormat) ||
      isFloat(to.sampleFormat) || isDsd(from.sampleFormat) ||
      isDsd(to.sampleFormat))
    return std::nullopt;
  const unsigned bits = significantBits(from);
  const auto room = unsigned(sampleBits(to.sampleFormat));
  if (room > bits)
    return zeroPadding(bits, room);
  return SignalStep{kRepack, "Repacked",
                    std::format("{}-bit, {} bytes to {}", bits,
                                sampleSize(from.sampleFormat),
                                sampleSize(to.sampleFormat)),
                    true};
}
} // namespace signal_step
