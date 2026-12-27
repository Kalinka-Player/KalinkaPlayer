#pragma once

#include <string>

/// The containers and streams the graph decodes.
enum AudioFormat {
  FormatFlac = 0,
  FormatMpeg,
  FormatVorbis,
  FormatUnsupported,
  FormatDsd,
  FormatWav,
  FormatDash,
  FormatMp4,
  FormatAdts,
  FormatMusicPcm,
  FormatLivePcm,
  FormatMusepack
};

/**
 * @brief The format of a source declared as @p mimeType, which may be a full
 * media type with parameters or a bare codec name.
 *
 * The suffix of @p uri decides only where nothing, or just
 * application/octet-stream, was declared.
 */
AudioFormat audioFormatOf(const std::string &mimeType, const std::string &uri);
