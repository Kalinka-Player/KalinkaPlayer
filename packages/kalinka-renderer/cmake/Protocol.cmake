# kalinka_add_protocol(), which generates the C++ of a .proto file, and
# kalinka_audio_messages: the messages every protocol of ours shares.

include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)

include(${CMAKE_CURRENT_LIST_DIR}/AudioGraph.cmake)

# Protobuf's package config includes its transitive dependencies, such as Abseil.
find_package(Protobuf CONFIG QUIET)
if(NOT Protobuf_FOUND)
  find_package(Protobuf MODULE REQUIRED)
endif()

# A library <target> of the protobuf-lite C++ of <root>/<stem>.proto.
function(kalinka_add_protocol target root stem)
  set(shared ${KALINKA_RENDERER_DIR}/proto)
  set(generated ${CMAKE_CURRENT_BINARY_DIR}/proto_gen/${target})
  file(MAKE_DIRECTORY ${generated})
  add_custom_command(
    OUTPUT ${generated}/${stem}.pb.cc ${generated}/${stem}.pb.h
    COMMAND protobuf::protoc -I ${root} -I ${shared} --cpp_out=${generated}
            ${root}/${stem}.proto
    DEPENDS ${root}/${stem}.proto ${shared}/kalinka/audio/v1/audio.proto
    COMMENT "Generating C++ protobuf sources from ${stem}.proto"
  )
  add_library(${target} STATIC ${generated}/${stem}.pb.cc)
  target_include_directories(${target} SYSTEM PUBLIC ${generated})
  target_link_libraries(${target} PUBLIC protobuf::libprotobuf-lite)
endfunction()

kalinka_add_protocol(kalinka_audio_proto
  ${KALINKA_RENDERER_DIR}/proto kalinka/audio/v1/audio)

add_library(kalinka_audio_messages STATIC
  ${KALINKA_RENDERER_DIR}/src/protocol/AudioMessages.cpp
)
target_include_directories(kalinka_audio_messages PUBLIC
  ${KALINKA_RENDERER_DIR}/src
)
target_link_libraries(kalinka_audio_messages PUBLIC
  kalinka_audio_graph
  kalinka_audio_proto
)
