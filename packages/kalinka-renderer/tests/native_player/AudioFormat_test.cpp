#include "AudioFormat.h"

#include <gtest/gtest.h>

TEST(AudioFormat, ADeclaredTypeOutranksTheSuffix) {
  EXPECT_EQ(audioFormatOf("audio/mpeg", "http://h/a.flac"), FormatMpeg);
  EXPECT_EQ(audioFormatOf(" Audio/FLAC ; rate=1", "http://h/a"), FormatFlac);
  EXPECT_EQ(audioFormatOf("application/dash+xml", "http://h/a"), FormatDash);
  EXPECT_EQ(audioFormatOf("text/plain", "http://h/a.flac"), FormatUnsupported);
}

TEST(AudioFormat, TheSuffixDecidesWhenNoTypeIsDeclared) {
  EXPECT_EQ(audioFormatOf("", "http://h/A.FLAC?key=a.mp3"), FormatFlac);
  EXPECT_EQ(audioFormatOf("application/octet-stream", "smb://h/s/a.dsf"),
            FormatDsd);
  EXPECT_EQ(audioFormatOf("", "file:///a.mpd"), FormatDash);
  EXPECT_EQ(audioFormatOf("", "file:///a"), FormatUnsupported);
  EXPECT_EQ(audioFormatOf("", "smb://h/s/Track #1.flac"), FormatFlac);
  EXPECT_EQ(audioFormatOf("", "file:///Why?.mp3"), FormatMpeg);
}
