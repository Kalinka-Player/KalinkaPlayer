# kalinka_renderer_proto and kalinka_core_link: what a process needs to register
# with a Core and stay connected to it, whatever it then does for it.

include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)

# Protobuf's package config includes its transitive dependencies, such as Abseil.
find_package(Protobuf CONFIG QUIET)
if(NOT Protobuf_FOUND)
  find_package(Protobuf MODULE REQUIRED)
endif()
# CONFIG: use Boost's own package config (the FindBoost module is removed in
# new CMake, policy CMP0167). Header-only use: asio + beast.
find_package(Boost CONFIG REQUIRED)
find_package(spdlog REQUIRED)
find_package(Threads REQUIRED)

# --- kalinka_renderer_proto: generated protobuf-lite C++ ---------------------
set(PROTO_FILE ${KALINKA_RENDERER_DIR}/proto/kalinka/renderer/v1/renderer.proto)
set(PROTO_GEN_DIR ${CMAKE_CURRENT_BINARY_DIR}/proto_gen)
file(MAKE_DIRECTORY ${PROTO_GEN_DIR})

add_custom_command(
  OUTPUT ${PROTO_GEN_DIR}/kalinka/renderer/v1/renderer.pb.cc
         ${PROTO_GEN_DIR}/kalinka/renderer/v1/renderer.pb.h
  COMMAND protobuf::protoc
          -I ${KALINKA_RENDERER_DIR}/proto
          --cpp_out=${PROTO_GEN_DIR}
          ${PROTO_FILE}
  DEPENDS ${PROTO_FILE}
  COMMENT "Generating C++ protobuf sources from renderer.proto"
)

add_library(kalinka_renderer_proto STATIC
  ${PROTO_GEN_DIR}/kalinka/renderer/v1/renderer.pb.cc
)
target_include_directories(kalinka_renderer_proto SYSTEM PUBLIC ${PROTO_GEN_DIR})
target_link_libraries(kalinka_renderer_proto PUBLIC protobuf::libprotobuf-lite)

add_library(kalinka_core_link STATIC
  ${KALINKA_RENDERER_DIR}/src/Daemon.cpp
  ${KALINKA_RENDERER_DIR}/src/Identity.cpp
  ${KALINKA_RENDERER_DIR}/src/ProcessSetup.cpp
  ${KALINKA_RENDERER_DIR}/src/native_player/Log.cpp
  ${KALINKA_RENDERER_DIR}/src/net/Handshake.cpp
  ${KALINKA_RENDERER_DIR}/src/net/WsTransport.cpp
)
target_include_directories(kalinka_core_link PUBLIC ${KALINKA_RENDERER_DIR}/src)
target_link_libraries(kalinka_core_link PUBLIC
  kalinka_renderer_proto
  Boost::headers
  spdlog::spdlog
  Threads::Threads
)
