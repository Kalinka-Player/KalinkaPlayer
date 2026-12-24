include_guard()
get_filename_component(KALINKA_RENDERER_DIR ${CMAKE_CURRENT_LIST_DIR}/.. ABSOLUTE)

# kalinka_package_version(<out> <shell function>)
# Sets <out> to the release this package is built as: -DKALINKA_VERSION, or what
# the function in the package's scripts/version.sh prints.
function(kalinka_package_version out shell_function)
  # Packaging passes -DKALINKA_VERSION on each configure; cached, it would
  # outlive the commit it named, so a plain build asks git instead.
  set(version "${KALINKA_VERSION}")
  unset(KALINKA_VERSION CACHE)
  if(NOT version)
    execute_process(
      COMMAND bash -c ". scripts/version.sh && ${shell_function}"
      WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
      OUTPUT_VARIABLE version
      OUTPUT_STRIP_TRAILING_WHITESPACE
      RESULT_VARIABLE version_result
      ERROR_QUIET)
    if(version_result EQUAL 0 AND version)
      execute_process(
        COMMAND git rev-parse --path-format=absolute --git-path logs/HEAD
        WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
        OUTPUT_VARIABLE head_log
        OUTPUT_STRIP_TRAILING_WHITESPACE
        ERROR_QUIET)
      if(EXISTS "${head_log}")
        # Re-derive after every commit or checkout, not just the first configure.
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${head_log}")
      endif()
    else()
      # Unparseable, so a Core never takes it for a release to upgrade from.
      set(version "unknown")
    endif()
  endif()
  message(STATUS "${PROJECT_NAME} version: ${version}")
  set(${out} "${version}" PARENT_SCOPE)
endfunction()
