#pragma once

#include "../native_player/SignalPath.h"
#include "kalinka/audio/v1/audio.pb.h"

/// The graph's own account of audio, as the messages every protocol shares.
namespace audio_messages {

void fillAudioFormat(const StreamAudioFormat &format,
                     kalinka::audio::v1::AudioFormat &out);

/// What a decoder put out: as fillAudioFormat(), but DSD by its own one-bit
/// rate and not by the frames that carry it.
void fillDecodedFormat(const StreamAudioFormat &format,
                       kalinka::audio::v1::AudioFormat &out);

void fillSignalPath(const SignalPath &path,
                    kalinka::audio::v1::SignalPath &out);

} // namespace audio_messages
