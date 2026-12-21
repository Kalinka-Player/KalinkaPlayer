# The browser renderer's DSD converter: the renderer's own DSD reader,
# converter and quantiser compiled to WebAssembly, as scripts/build_wasm.sh
# runs it under Emscripten.
cmake_minimum_required(VERSION 3.24)
project(kalinka_dsd_wasm LANGUAGES CXX)

if(NOT EMSCRIPTEN)
  message(FATAL_ERROR "Configure this project with Emscripten's emcmake")
endif()

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

# The same module from any checkout and build folder: no path of either is
# compiled in, as Highway's file names otherwise are.
get_filename_component(renderer ${CMAKE_CURRENT_SOURCE_DIR}/.. ABSOLUTE)
add_compile_options(-ffile-prefix-map=${CMAKE_BINARY_DIR}=build
                    -ffile-prefix-map=${renderer}=kalinka-renderer)

include(FetchContent)
set(HWY_ENABLE_CONTRIB OFF CACHE BOOL "" FORCE)
set(HWY_ENABLE_EXAMPLES OFF CACHE BOOL "" FORCE)
set(HWY_ENABLE_INSTALL OFF CACHE BOOL "" FORCE)
set(HWY_ENABLE_TESTS OFF CACHE BOOL "" FORCE)
set(BUILD_TESTING OFF CACHE BOOL "" FORCE)
FetchContent_Declare(highway
  URL https://github.com/google/highway/archive/refs/tags/1.3.0.tar.gz
  URL_HASH SHA256=07b3c1ba2c1096878a85a31a5b9b3757427af963b1141ca904db2f9f4afe0bc2
  DOWNLOAD_EXTRACT_TIMESTAMP TRUE
)
FetchContent_MakeAvailable(highway)

set(src ${CMAKE_CURRENT_SOURCE_DIR}/../src)
set(player ${src}/native_player)
add_executable(kalinka_dsd
  ${src}/browser/DsdPcmStream.cpp
  ${src}/browser/FlacFragments.cpp
  ${src}/browser/KalinkaDsdApi.cpp
  ${player}/DsdBlockKernels.cpp
  ${player}/DsdContainer.cpp
  ${player}/DsdTransport.cpp
  ${player}/dsp/dsd/ByteHistory.cpp
  ${player}/dsp/dsd/DsdFilterSetting.cpp
  ${player}/dsp/dsd/DsdGainSetting.cpp
  ${player}/dsp/dsd/DsdKernels.cpp
  ${player}/dsp/dsd/DsdPcmRate.cpp
  ${player}/dsp/dsd/DsdToPcm.cpp
  ${player}/dsp/dsd/Stage1.cpp
  ${player}/dsp/fir/FirKernels.cpp
  ${player}/dsp/fir/HalfBandDecimator.cpp
  ${player}/dsp/fir/SymmetricFir.cpp
  ${player}/dsp/output/OutputKernels.cpp
  ${player}/dsp/output/Quantiser.cpp
  ${player}/dsp/output/TpdfDither.cpp
)
# The player directory too: Highway's dispatch includes each kernel source
# again by its path from there.
target_include_directories(kalinka_dsd PRIVATE ${src} ${player})
target_link_libraries(kalinka_dsd PRIVATE hwy)
# 128-bit SIMD and the exception handling every current browser has: the
# legacy instructions, which a browser renderer probes for before it offers
# DSD.
target_compile_options(kalinka_dsd PRIVATE -msimd128 -fwasm-exceptions)
target_link_options(kalinka_dsd PRIVATE
  -fwasm-exceptions
  -sWASM_LEGACY_EXCEPTIONS=1
  -sMODULARIZE=1
  -sEXPORT_NAME=createKalinkaDsd
  -sENVIRONMENT=worker,node
  -sALLOW_MEMORY_GROWTH=1
  -sEXPORTED_FUNCTIONS=_malloc,_free
  -sEXPORTED_RUNTIME_METHODS=HEAPU8,UTF8ToString,ccall
)
set_target_properties(kalinka_dsd PROPERTIES SUFFIX ".js")
