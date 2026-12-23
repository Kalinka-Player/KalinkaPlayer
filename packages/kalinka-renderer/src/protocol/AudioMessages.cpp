#include "AudioMessages.h"

namespace audio_pb = kalinka::audio::v1;

namespace audio_messages {

void fillAudioFormat(const StreamAudioFormat &format,
                     audio_pb::AudioFormat &out) {
  out.set_sample_rate_hz(format.sampleRate);
  out.set_channels(format.channels);
  out.set_bits_per_sample(format.bitsPerSample);
  out.set_sample_format(sampleFormatToString(format.sampleFormat));
}

void fillDecodedFormat(const StreamAudioFormat &format,
                       audio_pb::AudioFormat &out) {
  fillAudioFormat(format, out);
  if (format.dsdSampleRate) {
    out.set_sample_rate_hz(format.dsdSampleRate);
    out.set_bits_per_sample(1);
    out.set_sample_format("DSD");
  }
}

void fillSignalPath(const SignalPath &path, audio_pb::SignalPath &out) {
  out.clear_steps();
  for (const SignalStep &step : path.steps) {
    audio_pb::SignalStep *added = out.add_steps();
    added->set_kind(step.kind);
    added->set_name(step.name);
    added->set_summary(step.summary);
    added->set_bit_perfect(step.bitPerfect);
  }
  out.set_latency_ms(path.latencyMs);
}

} // namespace audio_messages
