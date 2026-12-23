# kalinka_process: what a program of ours needs to run as a daemon and log.

include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)
find_package(spdlog REQUIRED)

add_library(kalinka_process STATIC
  ${KALINKA_RENDERER_DIR}/src/Daemon.cpp
  ${KALINKA_RENDERER_DIR}/src/ProcessSetup.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Log.cpp
)
target_include_directories(kalinka_process PUBLIC ${KALINKA_RENDERER_DIR}/src)
target_link_libraries(kalinka_process PUBLIC spdlog::spdlog)
