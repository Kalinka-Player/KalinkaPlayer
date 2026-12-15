#pragma once

#include "AudioSampleFormat.h"

#include <cstdint>
#include <span>
#include <vector>

// How DSD bytes are laid out for the device that takes them, apart from
// DsdFormat's ALSA probing so that reading a DSD file needs no sound system.

/// One channel's one-bit samples in one frame of DSD transport @p format.
/// @throws std::invalid_argument for a format that is not a DSD transport.
unsigned dsdBitsPerFrame(AudioSampleFormat format);

// Input is interleaved, chronological, MSB-first DSD bytes. A final partial
// transport frame is filled with the DSD silence pattern, never PCM zeros.
// DSD_U8 and DSD_RAW hand the input back as it came, without a copy.
std::vector<uint8_t> packDsd(std::vector<uint8_t> input, unsigned channels,
                             AudioSampleFormat format, uint64_t firstFrame);

// The emitter owns the marker clock, including silence during a pause and
// source changes. Updates only marker/padding bytes, never the DSD payload.
void stampDopMarkers(std::span<uint8_t> output, unsigned channels,
                     AudioSampleFormat format, uint64_t &frame);
