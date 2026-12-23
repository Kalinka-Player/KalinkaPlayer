cmake_minimum_required(VERSION 3.28)
project(kalinka-transcoder LANGUAGES C CXX)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(renderer_cmake ${CMAKE_CURRENT_SOURCE_DIR}/../kalinka-renderer/cmake)
include(${renderer_cmake}/Version.cmake)
include(${renderer_cmake}/AudioGraph.cmake)
include(${renderer_cmake}/CoreLink.cmake)
include(cmake/Smb2.cmake)

# --- kalinka_transcoder_core: all but main, for the tests to link ------------
add_library(kalinka_transcoder_core STATIC
  src/AudioEncoder.cpp
  src/PcmConverter.cpp
  src/SmbFile.cpp
  src/SmbInputNode.cpp
  src/StreamServer.cpp
  src/Transcode.cpp
  src/TranscodeRequest.cpp
  src/TranscodeStore.cpp
  src/TranscoderSession.cpp
)
target_include_directories(kalinka_transcoder_core PUBLIC src)
target_link_libraries(kalinka_transcoder_core
  PUBLIC kalinka_audio_graph kalinka_core_link
  PRIVATE smb2)

add_executable(kalinka-transcoder src/main.cpp)
target_link_libraries(kalinka-transcoder PRIVATE kalinka_transcoder_core)

# Only these sources, so a new version does not recompile the rest.
set_source_files_properties(src/main.cpp src/TranscoderSession.cpp PROPERTIES
  COMPILE_DEFINITIONS KALINKA_TRANSCODER_VERSION="${kalinka_renderer_version}")

include(GNUInstallDirs)
install(TARGETS kalinka-transcoder RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})

find_package(GTest CONFIG)
if(GTest_FOUND)
  enable_testing()
  add_subdirectory(tests)
endif()
