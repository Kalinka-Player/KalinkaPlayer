# smb2: libsmb2, built in, since Fedora does not package it.

include(FetchContent)
# Point FETCHCONTENT_SOURCE_DIR_LIBSMB2 at the extracted archive for offline
# builds.
FetchContent_Declare(libsmb2
  URL https://codeload.github.com/sahlberg/libsmb2/tar.gz/refs/tags/libsmb2-7.0.0
  URL_HASH SHA256=494c238c7b067781d5ceaa89bb588add88d3e6ad3733fb1f65d296ac23fc5590
  EXCLUDE_FROM_ALL)
foreach(option BUILD_SHARED_LIBS ENABLE_EXAMPLES ENABLE_UTILS ENABLE_LIBKRB5
               ENABLE_GSSAPI ENABLE_LIBDCERPC ENABLE_LIBQUIC ENABLE_RDMA)
  set(${option} OFF CACHE BOOL "" FORCE)
endforeach()
FetchContent_MakeAvailable(libsmb2)
