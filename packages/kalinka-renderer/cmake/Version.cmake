# kalinka_renderer_version: the release this source tree builds, which every
# program built from it states.

include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)

# Packaging passes -DKALINKA_VERSION on each configure; cached, it would
# outlive the commit it named, so a plain build asks git instead.
set(kalinka_renderer_version "${KALINKA_VERSION}")
unset(KALINKA_VERSION CACHE)
if(NOT kalinka_renderer_version)
  execute_process(
    COMMAND bash -c ". scripts/version.sh && renderer_version"
    WORKING_DIRECTORY ${KALINKA_RENDERER_DIR}
    OUTPUT_VARIABLE kalinka_renderer_version
    OUTPUT_STRIP_TRAILING_WHITESPACE
    RESULT_VARIABLE version_result
    ERROR_QUIET)
  if(version_result EQUAL 0 AND kalinka_renderer_version)
    execute_process(
      COMMAND git rev-parse --path-format=absolute --git-path logs/HEAD
      WORKING_DIRECTORY ${KALINKA_RENDERER_DIR}
      OUTPUT_VARIABLE head_log
      OUTPUT_STRIP_TRAILING_WHITESPACE
      ERROR_QUIET)
    if(EXISTS "${head_log}")
      # Re-derive after every commit or checkout, not just the first configure.
      set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${head_log}")
    endif()
  else()
    # Unparseable, so a Core never takes it for a release to upgrade from.
    set(kalinka_renderer_version "unknown")
  endif()
endif()
message(STATUS "kalinka-renderer version: ${kalinka_renderer_version}")
