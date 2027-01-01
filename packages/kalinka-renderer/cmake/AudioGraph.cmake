# kalinka_audio_graph: inputs, decoders and DSP, with no sound card and no
# protocol. Included by every package that runs the graph.

include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)

# CONFIG: use Boost's own package config (the FindBoost module is removed in
# new CMake, policy CMP0167). Header-only use: asio + beast.
find_package(Boost CONFIG REQUIRED)
find_package(spdlog REQUIRED)
find_package(Threads REQUIRED)
find_package(CURL 7.85 REQUIRED) # CURLOPT_PROTOCOLS_STR for profile downloads
find_package(PkgConfig REQUIRED)
pkg_check_modules(FLACPP REQUIRED IMPORTED_TARGET flac++)
pkg_check_modules(VORBISFILE REQUIRED IMPORTED_TARGET vorbisfile)
pkg_check_modules(XML2 REQUIRED IMPORTED_TARGET libxml-2.0)
find_path(SOXR_INCLUDE_DIR soxr.h REQUIRED)
find_library(SOXR_LIBRARY NAMES soxr REQUIRED)
# Debian 13's 1.2.0 is the floor the DSP kernels are written against.
find_package(hwy 1.2 CONFIG REQUIRED)
# faad2 ships a pkg-config file only from 2.11; Debian bookworm has 2.10.
find_path(FAAD2_INCLUDE_DIR neaacdec.h)
find_library(FAAD2_LIBRARY faad)
if(NOT FAAD2_INCLUDE_DIR OR NOT FAAD2_LIBRARY)
  message(FATAL_ERROR "faad2 not found: install libfaad-dev or faad2-devel")
endif()
# libmpcdec ships no pkg-config file.
find_path(MPCDEC_INCLUDE_DIR mpc/mpcdec.h)
find_library(MPCDEC_LIBRARY mpcdec)
if(NOT MPCDEC_INCLUDE_DIR OR NOT MPCDEC_LIBRARY)
  message(FATAL_ERROR "libmpcdec not found: install libmpcdec-dev or libmpcdec-devel")
endif()
pkg_check_modules(CURLPP REQUIRED IMPORTED_TARGET curlpp)
# Debian's curlpp.pc emits a relative "-Iinclude" (empty ${prefix}), which
# CMake rejects on the imported target. The headers are in the default search
# path there, so keeping only absolute entries loses nothing.
get_target_property(_curlpp_incs PkgConfig::CURLPP INTERFACE_INCLUDE_DIRECTORIES)
if(_curlpp_incs)
  list(FILTER _curlpp_incs INCLUDE REGEX "^/")
  set_target_properties(PkgConfig::CURLPP PROPERTIES
    INTERFACE_INCLUDE_DIRECTORIES "${_curlpp_incs}")
endif()

# Point FETCHCONTENT_SOURCE_DIR_PFFFT at the extracted archive for offline builds.
include(FetchContent)
if(POLICY CMP0135)
  cmake_policy(SET CMP0135 NEW)
endif()
FetchContent_Declare(pffft
  URL https://codeload.github.com/marton78/pffft/tar.gz/refs/tags/v1.3.0
  URL_HASH SHA256=055058d886e72b45e797179681b0d8b658688a37c1dc6fdbff2094074d9515ac
  SOURCE_SUBDIR unused-upstream-build)
FetchContent_MakeAvailable(pffft)
add_library(kalinka_pffft STATIC
  ${pffft_SOURCE_DIR}/src/pffft.c
  ${pffft_SOURCE_DIR}/src/pffft_double.c
  ${pffft_SOURCE_DIR}/src/pffft_common.c)
target_include_directories(kalinka_pffft SYSTEM PUBLIC ${pffft_SOURCE_DIR}/include/pffft)

add_library(kalinka_audio_graph STATIC
  ${KALINKA_RENDERER_DIR}/src/native_player/AacDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AdtsStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AlacDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AudioFormat.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AudioGraphHttpStream.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AudioGraphNode.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AudioStreamSwitcher.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/PlaybackEvents.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/AudioSampleFormat.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/ByteRing.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/BufferedStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Config.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/ContainerStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/DsdBlockKernels.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/DsdContainer.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/DsdTransport.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/DashStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/DashManifest.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/FragmentedMp4.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/FlacFrameDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/FlacStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/LivePcmStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/LivePcmClock.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Mp4.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Mp4SampleTable.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Mp4StreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Mp3StreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Mp3Trailers.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/MusepackStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/SampleDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/SignalPath.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/SourceStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/StreamNodes.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/StateMonitor.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/StreamState.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/TrackDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/VorbisStreamDecoder.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/WavContainer.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/peq/RoomEq.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/peq/ParallelPeq.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/peq/PeqKernels.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/DelayLine.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/DspStage.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/ByteHistory.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdKernels.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdToPcm.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdToPcmProcessor.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdFilterSetting.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdGainSetting.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/DsdPcmRate.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/dsd/Stage1.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/LiveFir.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/FirFilterBank.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/FirImpulse.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/FirRoomCorrection.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/FirKernels.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/HalfBandDecimator.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/fir/SymmetricFir.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/GainRamp.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/DsdMeterAnalyzer.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/LevelMeter.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/Spectrum.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/OutputFade.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/OutputFormat.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/OutputKernels.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/SpeakerMap.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/Subwoofer.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/OutputStage.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/PackedFade.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/PlanarPcm.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/Quantiser.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/dsp/output/TpdfDither.cpp
)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
  enable_language(ASM)
  target_sources(kalinka_audio_graph PRIVATE
    ${KALINKA_RENDERER_DIR}/src/native_player/dsp/peq/ParallelPeqAarch64.S)
endif()
# The source directory too: Highway's dispatch includes each kernel source
# again by its path from there, once per instruction set.
target_include_directories(kalinka_audio_graph PRIVATE ${FAAD2_INCLUDE_DIR})
target_include_directories(kalinka_audio_graph PUBLIC
  ${KALINKA_RENDERER_DIR}/src/native_player
  ${SOXR_INCLUDE_DIR}
  ${MPCDEC_INCLUDE_DIR})
target_link_libraries(kalinka_audio_graph PRIVATE kalinka_pffft PUBLIC
  CURL::libcurl
  PkgConfig::CURLPP
  PkgConfig::FLACPP
  PkgConfig::VORBISFILE
  PkgConfig::XML2
  ${FAAD2_LIBRARY}
  ${MPCDEC_LIBRARY}
  ${SOXR_LIBRARY}
  Boost::headers
  spdlog::spdlog
  Threads::Threads
  hwy::hwy
)
# ARMv6 has no 64-bit exclusive load, so its 64-bit atomics are libatomic calls.
include(CheckCXXSourceCompiles)
check_cxx_source_compiles([=[
#include <atomic>
#include <cstdint>
std::atomic<std::uint64_t> count;
std::atomic<double> gain;
int main() {
  count.fetch_add(1);
  gain.store(gain.load() * 2);
  return static_cast<int>(count.load());
}
]=] KALINKA_ATOMICS_INLINE)
if(NOT KALINKA_ATOMICS_INLINE)
  target_link_libraries(kalinka_audio_graph PUBLIC atomic)
endif()
