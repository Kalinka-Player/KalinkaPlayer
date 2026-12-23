#include "StreamNodes.h"

#include "FileInputNode.h"
#include "TestHelpers.h"

namespace {
const std::string kTone = std::string(KALINKA_TEST_FILES_DIR) + "/tone440.flac";
const DsdOutput kNoDsd = std::unexpected("no DSD here");

struct Opened {
  std::vector<std::string> urls;
  InputFactory factory = [this](StreamId id, const std::string &url,
                                AudioFormat) {
    urls.push_back(url);
    return std::make_shared<FileInputNode>(id, kTone);
  };
};
} // namespace

TEST(StreamNodes, DecodesWhateverInputItIsGiven) {
  Opened opened;
  StreamNodes nodes(5, "smb://nas/music/tone.flac", {}, kNoDsd, FormatFlac, 0,
                    {}, opened.factory);

  const auto state =
      waitForStatus(*nodes.output(), AudioGraphNodeState::STREAMING,
                    std::chrono::seconds(5));
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->streamType, StreamType::FRAMES);
  EXPECT_EQ(state.streamId, 5u);
  EXPECT_EQ(opened.urls,
            std::vector<std::string>{"smb://nas/music/tone.flac"});
}

TEST(StreamNodes, OpensNothingItCannotDecode) {
  Opened opened;
  StreamNodes unknown(1, "http://h/a.txt", {}, kNoDsd, FormatUnsupported, 0, {},
                      opened.factory);
  StreamNodes dsd(2, "http://h/a.dsf", {}, kNoDsd, FormatDsd, 0, {},
                  opened.factory);
  StreamNodes range(3, "http://h/a.mp3", {}, kNoDsd, FormatMpeg, 0,
                    FrameRange{0, 10, 44100}, opened.factory);

  for (const auto *nodes : {&unknown, &dsd, &range})
    EXPECT_EQ(nodes->output()->getState().state, AudioGraphNodeState::ERROR);
  EXPECT_EQ(dsd.output()->getState().error->message, "no DSD here");
  EXPECT_TRUE(opened.urls.empty());
}
