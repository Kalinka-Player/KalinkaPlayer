set(renderer_tests ${KALINKA_RENDERER_DIR}/tests)

add_executable(kalinka-transcoder-tests
  AudioEncoder_test.cpp
  ControlSession_test.cpp
  PcmConverter_test.cpp
  SmbInputNode_test.cpp
  StreamServer_test.cpp
  Transcode_test.cpp
  TranscodeRequest_test.cpp
  ${renderer_tests}/dsp/SigmaDelta.cpp
  ${renderer_tests}/dsp/Signals.cpp
  ${renderer_tests}/native_player/LocalHttpServer.cpp
)
target_include_directories(kalinka-transcoder-tests PRIVATE
  ${renderer_tests}/dsp
  ${renderer_tests}/native_player
)
target_compile_definitions(kalinka-transcoder-tests PRIVATE
  KALINKA_TEST_DATA_DIR="${renderer_tests}/data"
  KALINKA_TEST_FILES_DIR="${renderer_tests}/native_player/files"
)
target_link_libraries(kalinka-transcoder-tests PRIVATE
  kalinka_transcoder_core
  smb2
  GTest::gtest_main
)
include(GoogleTest)
# TIMEOUT: a deadlock regression hangs instead of failing.
gtest_discover_tests(kalinka-transcoder-tests PROPERTIES TIMEOUT 60)
