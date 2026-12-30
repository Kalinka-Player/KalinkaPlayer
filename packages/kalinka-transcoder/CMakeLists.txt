cmake_minimum_required(VERSION 3.28)
project(kalinka-transcoder LANGUAGES C CXX)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# rpmbuild enters through a symlink, beside which there is no renderer.
file(REAL_PATH ${CMAKE_CURRENT_SOURCE_DIR} package_dir)
set(renderer_cmake ${package_dir}/../kalinka-renderer/cmake)
include(${renderer_cmake}/Version.cmake)
kalinka_package_version(kalinka_transcoder_version transcoder_version)
include(${renderer_cmake}/AudioGraph.cmake)
include(${renderer_cmake}/Protocol.cmake)
include(${renderer_cmake}/Process.cmake)
include(cmake/Smb2.cmake)

kalinka_add_protocol(kalinka_transcoder_proto
  ${CMAKE_CURRENT_SOURCE_DIR}/proto kalinka/transcoder/v1/transcoder)
target_link_libraries(kalinka_transcoder_proto PUBLIC kalinka_audio_proto)

# --- kalinka_transcoder_core: all but main, for the tests to link ------------
pkg_check_modules(VORBISENC REQUIRED IMPORTED_TARGET vorbisenc vorbis ogg)
add_library(kalinka_transcoder_core STATIC
  src/AudioEncoder.cpp
  src/ControlLink.cpp
  src/ControlServer.cpp
  src/ControlSession.cpp
  src/OpenTranscode.cpp
  src/PcmConverter.cpp
  src/Playback.cpp
  src/SmbFile.cpp
  src/SmbSessionPool.cpp
  src/SmbRelay.cpp
  src/SmbInputNode.cpp
  src/StreamServer.cpp
  src/Transcode.cpp
  src/TranscodeRequest.cpp
  src/TranscodeStore.cpp
  src/VorbisEncoder.cpp
)
target_include_directories(kalinka_transcoder_core PUBLIC src)
target_link_libraries(kalinka_transcoder_core
  PUBLIC kalinka_audio_messages kalinka_transcoder_proto PkgConfig::VORBISENC
  PRIVATE smb2)

add_executable(kalinka-transcoder src/main.cpp)
target_link_libraries(kalinka-transcoder PRIVATE
  kalinka_transcoder_core kalinka_process)

# Only this source, so a new version does not recompile the rest.
set_source_files_properties(src/main.cpp PROPERTIES
  COMPILE_DEFINITIONS KALINKA_TRANSCODER_VERSION="${kalinka_transcoder_version}")

include(GNUInstallDirs)
install(TARGETS kalinka-transcoder RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
install(FILES ${KALINKA_RENDERER_DIR}/third_party/PFFFT-LICENSE.txt
  DESTINATION ${CMAKE_INSTALL_DOCDIR})
install(FILES ${libsmb2_SOURCE_DIR}/COPYING
  DESTINATION ${CMAKE_INSTALL_DOCDIR} RENAME libsmb2-COPYING.txt)
install(FILES ${libsmb2_SOURCE_DIR}/LICENCE-LGPL-2.1.txt
  DESTINATION ${CMAKE_INSTALL_DOCDIR} RENAME libsmb2-LGPL-2.1.txt)

find_package(GTest CONFIG)
if(GTest_FOUND)
  enable_testing()
  add_subdirectory(tests)
endif()
