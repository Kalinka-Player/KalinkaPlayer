#include "AudioGraphHttpStream.h"
#include "ContainerTestSupport.h"
#include "ErrorFakeNode.h"
#include "FileInputNode.h"
#include "LiveInputNode.h"
#include "LocalHttpServer.h"
#include "Mp3StreamDecoder.h"
#include "TestHelpers.h"
#include "minimp3/minimp3_ex.h"

#include <algorithm>
#include <fstream>
#include <gmock/gmock.h>
#include <gtest/gtest.h>
#include <iterator>
#include <memory>
#include <string_view>

class MockAudioGraphOutputNode : public AudioGraphOutputNode {
public:
  MOCK_METHOD(size_t, read, (void *data, size_t size), (override));
  MOCK_METHOD(size_t, waitForData, (std::stop_token stopToken, size_t size),
              (override));
  MOCK_METHOD(size_t, waitForDataFor,
              (std::stop_token stopToken, std::chrono::milliseconds timeout,
               size_t size),
              (override));
  MOCK_METHOD(size_t, seekTo, (size_t absolutePosition), (override));
};

class Mp3StreamDecoderTest : public ::testing::Test {
protected:
  void SetUp() override {
    decoder = std::make_unique<Mp3StreamDecoder>(1, 1024);
  }

  std::unique_ptr<Mp3StreamDecoder> decoder;

  const std::string mp3file = testFile("tone440.mp3");
};

TEST_F(Mp3StreamDecoderTest, ConstructorInitializesCorrectly) {
  ASSERT_NE(decoder, nullptr);
}

TEST_F(Mp3StreamDecoderTest, ConnectToThrowsIfInputNodeIsNull) {
  std::shared_ptr<AudioGraphOutputNode> outputNode = nullptr;
  ASSERT_THROW(decoder->connectTo(outputNode), std::invalid_argument);
}

TEST_F(Mp3StreamDecoderTest, ConnectToThrowsIfInputNodeAlreadyConnected) {
  std::shared_ptr<AudioGraphOutputNode> outputNode =
      std::make_shared<MockAudioGraphOutputNode>();
  decoder->connectTo(outputNode);
  ASSERT_THROW(decoder->connectTo(outputNode), std::invalid_argument);
}

TEST_F(Mp3StreamDecoderTest, DisconnectDoesNotThrow) {
  std::shared_ptr<AudioGraphOutputNode> outputNode =
      std::make_shared<MockAudioGraphOutputNode>();
  decoder->connectTo(outputNode);
  ASSERT_NO_THROW(decoder->disconnect(outputNode));
}

TEST_F(Mp3StreamDecoderTest, ReadFromFileStream) {
  auto outputNode = std::make_shared<FileInputNode>(1, mp3file);
  decoder->connectTo(outputNode);

  auto state = waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                             std::chrono::seconds(2));

  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
  ASSERT_TRUE(state.streamInfo.has_value());
  EXPECT_EQ(state.streamInfo.value().streamType, StreamType::FRAMES);
  EXPECT_EQ(state.streamInfo.value().format.sampleRate, 44100);
  EXPECT_EQ(state.streamInfo.value().format.channels, 2);
  EXPECT_EQ(state.streamInfo.value().format.bitsPerSample, 16);
  EXPECT_EQ(state.streamInfo.value().streamSize, 44100 * 5);
  EXPECT_EQ(state.streamInfo.value().format.sampleFormat,
            AudioSampleFormat::PCM16_LE);

  std::vector<uint8_t> data(256);

  auto dataAvailable = decoder->waitForDataFor(
      std::stop_token(), std::chrono::milliseconds(1000), 256);

  EXPECT_GE(dataAvailable, 256);
  EXPECT_EQ(decoder->read(data.data(), 256), 256);
}

TEST_F(Mp3StreamDecoderTest, ReadWholeFile) {
  auto outputNode = std::make_shared<FileInputNode>(1, mp3file);
  decoder->connectTo(outputNode);

  EXPECT_EQ(waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                          std::chrono::seconds(2))
                .state,
            AudioGraphNodeState::STREAMING);

  std::vector<uint8_t> data(256);

  while (decoder->getState().state != AudioGraphNodeState::FINISHED) {
    auto dataAvailable = decoder->waitForDataFor(
        std::stop_token(), std::chrono::milliseconds(2000), 256);

    EXPECT_GE(dataAvailable, 0);

    decoder->read(data.data(), std::min(data.size(), dataAvailable));
  }

  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::FINISHED);
}

TEST_F(Mp3StreamDecoderTest, ASeekOnceDecodedToTheEndNeverFinishes) {
  decoder = std::make_unique<Mp3StreamDecoder>(1, 64 * 1024 * 1024);
  decoder->connectTo(std::make_shared<FileInputNode>(1, mp3file));

  const auto seen = seekOnceDecodedToTheEnd(*decoder, 1000);

  EXPECT_EQ(std::count(seen.begin(), seen.end(), AudioGraphNodeState::FINISHED),
            0)
      << "a queued track would take over from a seek";
}

TEST_F(Mp3StreamDecoderTest, test_SeekTo_consistent) {
  auto outputNode = std::make_shared<FileInputNode>(1, mp3file);
  decoder->connectTo(outputNode);

  // Seek to 2s from the start
  decoder->seekTo(44100 * 2);

  auto state = waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                             std::chrono::seconds(2));
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.position, 44100 * 2);

  std::vector<uint8_t> data(256);

  auto dataAvailable = decoder->waitForDataFor(
      std::stop_token(), std::chrono::milliseconds(1000), 256);

  EXPECT_GE(dataAvailable, 256);
  EXPECT_EQ(decoder->read(data.data(), 256), 256);

  // Seek to 2s and read again
  decoder->seekTo(44100 * 2); // 2s from the start

  state = waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                        std::chrono::seconds(2));
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
  EXPECT_EQ(state.position, 44100 * 2);

  std::vector<uint8_t> newData(256);

  dataAvailable = decoder->waitForDataFor(std::stop_token(),
                                          std::chrono::milliseconds(1000), 256);

  EXPECT_GE(dataAvailable, 256);
  EXPECT_EQ(decoder->read(newData.data(), 256), 256);
  EXPECT_EQ(data, newData);
}

TEST_F(Mp3StreamDecoderTest, test_seekTo_correctness) {
  auto outputNode = std::make_shared<FileInputNode>(1, mp3file);
  decoder->connectTo(outputNode);

  auto state = waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                             std::chrono::seconds(2));
  EXPECT_EQ(state.state, AudioGraphNodeState::STREAMING);
  const auto totalFrames = state.streamInfo.value().streamSize;
  const auto totalBytes = (state.streamInfo.value().format.bitsPerSample / 8) *
                          state.streamInfo.value().format.channels *
                          totalFrames;
  const auto seekPos = totalFrames / 2;

  decoder->seekTo(seekPos);
  EXPECT_EQ(waitForStatus(*decoder, AudioGraphNodeState::STREAMING,
                          std::chrono::seconds(2))
                .state,
            AudioGraphNodeState::STREAMING);

  std::vector<uint8_t> data(1024);
  size_t dataRead = 0;

  while (decoder->getState().state != AudioGraphNodeState::FINISHED) {
    auto dataAvailable = decoder->waitForDataFor(
        std::stop_token(), std::chrono::milliseconds(2000), 1024);

    EXPECT_GE(dataAvailable, 0);

    dataRead +=
        decoder->read(data.data(), std::min(data.size(), dataAvailable));
  }

  EXPECT_EQ(dataRead, totalBytes / (totalFrames / seekPos));
}

// A decoder whose thread ended before the stream opened must still answer a
// seek; it used to wait forever for an initialisation that could not come.
TEST_F(Mp3StreamDecoderTest, seek_after_the_decoder_has_stopped_returns) {
  auto decoder = std::make_shared<Mp3StreamDecoder>(1, 16384);
  decoder->connectTo(std::make_shared<ErrorFakeNode>());
  waitForStatus(*decoder, AudioGraphNodeState::ERROR,
                std::chrono::milliseconds(2000));
  ASSERT_EQ(decoder->getState().state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(decoder->getState().error);
  EXPECT_EQ(decoder->getState().error->message, "Fake error message");

  EXPECT_TRUE(returnsWithin([decoder] { decoder->seekTo(0); },
                            std::chrono::milliseconds(2000)));
}

TEST_F(Mp3StreamDecoderTest, StartsAndContinuesWithoutEndOfStreamOrSeeking) {
  std::ifstream file(mp3file, std::ios::binary);
  const std::vector<uint8_t> encoded(std::istreambuf_iterator<char>(file), {});
  constexpr size_t prefix = 16384;
  ASSERT_GT(encoded.size(), prefix);
  auto source = std::make_shared<LiveInputNode>(encoded.size(), 1000);
  ASSERT_EQ(source->bytes.write(encoded.data(), prefix), prefix);
  decoder->connectTo(source);
  ASSERT_GE(decoder->waitForDataFor({}, std::chrono::seconds(2), 1024), 1024u);
  auto state = decoder->getState();
  ASSERT_TRUE(state.streamInfo);
  EXPECT_EQ(state.streamInfo->streamSize, 0u);
  EXPECT_EQ(state.streamInfo->format.sampleRate, 44100u);
  EXPECT_EQ(state.streamInfo->prebufferMs, 1000u);
  EXPECT_EQ(decoder->seekTo(0), size_t(-1));
  EXPECT_EQ(decoder->seekTo(44100), size_t(-1));
  ASSERT_EQ(
      source->bytes.write(encoded.data() + prefix, encoded.size() - prefix),
      encoded.size() - prefix);
  std::array<uint8_t, 1024> pcm;
  size_t total = 0;
  while (total < 44100 * 4) {
    ASSERT_GT(decoder->waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
    total += decoder->read(pcm.data(), pcm.size());
  }
  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::STREAMING);
  decoder->disconnect(source);
}

TEST_F(Mp3StreamDecoderTest, RadioPlaysThroughTheEndOfItsConnection) {
  LocalHttpServer server(mp3file);
  auto source = std::make_shared<AudioGraphHttpStream>(1, server.url("/radio"),
                                                       32768, 4096);
  decoder->connectTo(source);
  std::array<uint8_t, 1024> pcm;
  size_t total = 0;
  while (decoder->waitForDataFor({}, std::chrono::seconds(2), 1))
    total += decoder->read(pcm.data(), pcm.size());
  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::FINISHED);
  EXPECT_NEAR(double(total), 5 * 44100 * 4, 44100 * 4 / 5);
  EXPECT_EQ(server.requestsTo("/radio"), 2u);
}

namespace {
std::vector<uint8_t> mp3Fixture(const std::string &path = testFile("tone440.mp3")) {
  std::ifstream file(path, std::ios::binary);
  return {std::istreambuf_iterator<char>(file), {}};
}

// Remove the fixture's Info frame to exercise the scanned CBR path.
std::vector<uint8_t>
withoutInfoFrame(std::vector<uint8_t> bytes = mp3Fixture()) {
  mp3dec_t decoder{};
  mp3dec_init(&decoder);
  mp3dec_frame_info_t info{};
  std::array<mp3d_sample_t, MINIMP3_MAX_SAMPLES_PER_FRAME> pcm;
  mp3dec_decode_frame(&decoder, bytes.data(), bytes.size(), pcm.data(), &info);
  EXPECT_GT(info.frame_bytes, 0);
  bytes.erase(bytes.begin(), bytes.begin() + info.frame_bytes);
  return bytes;
}

std::vector<uint8_t> decodeMp3(std::shared_ptr<AudioGraphOutputNode> source) {
  Mp3StreamDecoder decoder(1, 16384);
  decoder.connectTo(std::move(source));
  auto pcm = container_test::drain(decoder);
  EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
  return pcm;
}

std::vector<uint8_t> codecPcm(const std::vector<uint8_t> &bytes) {
  mp3dec_ex_t decoder{};
  EXPECT_EQ(mp3dec_ex_open_buf(&decoder, bytes.data(), bytes.size(),
                               MP3D_SEEK_TO_SAMPLE), 0);
  std::array<mp3d_sample_t, MINIMP3_MAX_SAMPLES_PER_FRAME> pcm;
  std::vector<uint8_t> result;
  while (auto count = mp3dec_ex_read(&decoder, pcm.data(), pcm.size())) {
    const auto *data = reinterpret_cast<const uint8_t *>(pcm.data());
    result.insert(result.end(), data, data + count * sizeof(mp3d_sample_t));
  }
  mp3dec_ex_close(&decoder);
  return result;
}

std::vector<uint8_t> id3Trailer(size_t textBytes, bool footer) {
  auto appendSize = [](std::vector<uint8_t> &bytes, size_t size) {
    for (int shift = 21; shift >= 0; shift -= 7)
      bytes.push_back((size >> shift) & 0x7f);
  };
  std::vector<uint8_t> tag{'I', 'D', '3', 4, 0, uint8_t(footer ? 0x10 : 0)};
  appendSize(tag, 11 + textBytes);
  const auto header = tag;
  tag.insert(tag.end(), {'T', 'I', 'T', '2'});
  appendSize(tag, 1 + textBytes);
  tag.insert(tag.end(), {0, 0, 3}); // Flags and UTF-8 encoding.
  tag.resize(tag.size() + textBytes, 'x');
  if (footer) {
    tag.insert(tag.end(), {'3', 'D', 'I'});
    tag.insert(tag.end(), header.begin() + 3, header.end());
  }
  return tag;
}

std::vector<uint8_t> id3v1Tag() {
  std::vector<uint8_t> tag{'T', 'A', 'G'};
  tag.resize(127);
  tag.push_back(0xff); // No genre, as taggers write it.
  return tag;
}

std::vector<uint8_t> mgixTrailer() {
  std::vector<uint8_t> tag{'M', 'G', 'I', 'X', 0x24, 0x77, 0x03};
  tag.resize(128);
  return tag;
}

using container_test::Bytes;

Bytes enhancedId3() {
  Bytes tag{'T', 'A', 'G', '+'};
  tag.resize(227);
  return tag;
}

void append(Bytes &out, const Bytes &bytes) {
  out.insert(out.end(), bytes.begin(), bytes.end());
}

void little32(Bytes &out, uint32_t value) {
  for (unsigned shift = 0; shift < 32; shift += 8)
    out.push_back(uint8_t(value >> shift));
}

Bytes apeTag(unsigned version, bool header, unsigned valueSize = 4) {
  Bytes item;
  little32(item, valueSize);
  little32(item, 0);
  item.insert(item.end(), {'T', 'i', 't', 'l', 'e', 0});
  item.insert(item.end(), valueSize, 'x');
  const auto descriptor = [&](bool isHeader) {
    Bytes block{'A', 'P', 'E', 'T', 'A', 'G', 'E', 'X'};
    little32(block, version);
    little32(block, 32 + item.size());
    little32(block, 1);
    little32(block, (header ? 0x80000000u : 0) | (isHeader ? 0x20000000u : 0));
    block.resize(32);
    return block;
  };
  auto tag = header ? descriptor(true) : Bytes{};
  append(tag, item);
  append(tag, descriptor(false));
  return tag;
}

Bytes lyricsTag(bool v2) {
  const std::string_view text =
      v2 ? "LYRICSBEGININD0000210LYR00004test000033LYRICS200"
         : "LYRICSBEGINtestLYRICSEND";
  return {text.begin(), text.end()};
}

Bytes musicMatchTag(bool header, unsigned pictureBytes,
                    unsigned metadataBytes) {
  const std::string version = metadataBytes == 7868 ? "2.50" : "3.05";
  const std::string sync = std::string("18273645\0\0"
                                       "1.010000\0\0",
                                       20) +
                           version + "0000";
  Bytes info(sync.begin(), sync.end());
  info.resize(30);
  info.resize(256, ' ');
  Bytes tag = header ? info : Bytes{};
  const std::string_view ext = pictureBytes ? "jpg " : "    ";
  tag.insert(tag.end(), ext.begin(), ext.end());
  little32(tag, pictureBytes);
  tag.insert(tag.end(), pictureBytes, 'p');
  little32(tag, 0);
  append(tag, info);
  tag.insert(tag.end(), metadataBytes, '-');
  for (auto offset :
       {0u, 4u, 8 + pictureBytes, 12 + pictureBytes, 268 + pictureBytes})
    little32(tag, 10001 + offset);
  const auto footer = "Brava Software Inc." + std::string(13, ' ') + version +
                      std::string(12, ' ');
  tag.insert(tag.end(), footer.begin(), footer.end());
  return tag;
}

void expectSameAudio(const Bytes &audio, const Bytes &trailer,
                     size_t startMs = 0) {
  auto file = audio;
  append(file, trailer);
  Mp3StreamDecoder decoder(1, 16384, startMs);
  decoder.connectTo(std::make_shared<container_test::BytesInput>(file));
  const auto result = container_test::drain(decoder);
  const auto state = decoder.getState();
  ASSERT_EQ(state.state, AudioGraphNodeState::FINISHED);
  ASSERT_TRUE(state.streamInfo);
  auto reference = codecPcm(audio);
  ASSERT_FALSE(reference.empty());
  EXPECT_EQ(state.streamInfo->streamSize, reference.size() / 4);
  const auto skip = startMs * 44100 / 1000 * 4;
  ASSERT_LE(skip, reference.size());
  reference.erase(reference.begin(), reference.begin() + skip);
  EXPECT_EQ(result, reference);
}

std::vector<size_t> frameOffsets(const std::vector<uint8_t> &bytes) {
  std::vector<size_t> offsets;
  mp3dec_iterate_buf(
      bytes.data(), bytes.size(),
      [](void *offsets, const uint8_t *, int, int, size_t, uint64_t offset,
         mp3dec_frame_info_t *) {
        static_cast<std::vector<size_t> *>(offsets)->push_back(offset);
        return 0;
      },
      &offsets);
  return offsets;
}
} // namespace

TEST_F(Mp3StreamDecoderTest, FinishesCbrAudioWithTrailingId3v24Metadata) {
  auto bytes = withoutInfoFrame();
  LocalHttpServer plain({{"", std::string(bytes.begin(), bytes.end())}});
  const auto reference = decodeMp3(std::make_shared<AudioGraphHttpStream>(
      1, plain.url("/ranged"), 32768, 4096));
  ASSERT_FALSE(reference.empty());
  ASSERT_EQ(reference, codecPcm(bytes));
  for (const auto &[size, footer] :
       {std::pair<size_t, bool>{7, false}, {7, true}, {256 * 1024, true}}) {
    SCOPED_TRACE(size);
    SCOPED_TRACE(footer);
    auto tagged = bytes;
    const auto tag = id3Trailer(size, footer);
    tagged.insert(tagged.end(), tag.begin(), tag.end());
    LocalHttpServer server({{"", std::string(tagged.begin(), tagged.end())}});
    EXPECT_EQ(decodeMp3(std::make_shared<AudioGraphHttpStream>(
                  1, server.url("/ranged"), 32768, 4096)),
              reference);
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesAudioAndDurationAcrossTrailerStacks) {
  const auto audio = withoutInfoFrame();
  for (auto tag : {Bytes{}, id3v1Tag(), enhancedId3(), id3Trailer(7, true),
                   id3Trailer(7, false), id3Trailer(256 * 1024, false),
                   apeTag(1000, false), apeTag(2000, false), apeTag(2000, true),
                   lyricsTag(false), lyricsTag(true), Bytes(256)}) {
    SCOPED_TRACE(tag.size());
    append(tag, id3v1Tag());
    expectSameAudio(audio, tag);
  }
}

TEST_F(Mp3StreamDecoderTest,
       PreservesAudioBeforeMusicMatchWithOrWithoutPicture) {
  const auto audio = withoutInfoFrame();
  for (const auto size : {7868u, 7936u, 8004u, 8132u}) {
    SCOPED_TRACE(size);
    auto tag = musicMatchTag(size == 7868, size == 8004 ? 200000 : 0, size);
    append(tag, id3v1Tag());
    expectSameAudio(audio, tag);
  }
}

TEST_F(Mp3StreamDecoderTest, SeeksThroughAudioWithSeveralTrailingTags) {
  auto tag = id3Trailer(29, true);
  append(tag, lyricsTag(true));
  append(tag, apeTag(2000, true, 192 * 1024));
  append(tag, mgixTrailer());
  append(tag, id3v1Tag());
  expectSameAudio(withoutInfoFrame(), tag, 4500);
}

TEST_F(Mp3StreamDecoderTest, LeavesZerosInsideTheLastFrameIntact) {
  auto audio = withoutInfoFrame();
  std::fill_n(audio.end() - 160, 160, 0);
  for (size_t padding : {0, 1, 256, 24000}) {
    SCOPED_TRACE(padding);
    expectSameAudio(audio, Bytes(padding));
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesFreeFormatAudioBeforeLongPadding) {
  auto audio = withoutInfoFrame();
  for (auto at : frameOffsets(audio))
    audio[at + 2] &= 0x0f;
  const auto reference = codecPcm(audio);
  ASSERT_FALSE(reference.empty());
  for (size_t padding : {8192, 24000}) {
    SCOPED_TRACE(padding);
    auto file = audio;
    append(file, Bytes(padding));
    EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(file)),
              reference);
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesAudioWhenPaddingFollowsATag) {
  const auto audio = withoutInfoFrame();
  for (auto tag :
       {id3v1Tag(), mgixTrailer(), apeTag(2000, false), id3Trailer(100, true),
        id3Trailer(100, false), lyricsTag(true)}) {
    SCOPED_TRACE(tag.size());
    append(tag, Bytes(256));
    expectSameAudio(audio, tag);
  }
  auto musicMatch = musicMatchTag(false, 0, 8132);
  append(musicMatch, Bytes(9000));
  expectSameAudio(audio, musicMatch);
}

TEST_F(Mp3StreamDecoderTest, PrefersVerifiedTrailersToEmbeddedMarkers) {
  const auto audio = withoutInfoFrame();
  for (auto tag : {apeTag(2000, false, 1000), id3Trailer(1000, true),
                   id3Trailer(1000, false), id3Trailer(64 * 1024, false)}) {
    SCOPED_TRACE(tag.size());
    std::ranges::copy(std::string_view("TAG"), tag.end() - 128);
    expectSameAudio(audio, tag);
  }
  auto marked = audio;
  std::ranges::copy(std::string_view("MGIX"), marked.end() - 96);
  expectSameAudio(marked, Bytes(32));
  auto id3 = id3v1Tag();
  id3.back() = 0;
  std::ranges::copy(std::string_view("APETAGEX"), id3.begin() + 65);
  expectSameAudio(audio, id3);
  append(id3, Bytes(256));
  expectSameAudio(audio, id3);
}

TEST_F(Mp3StreamDecoderTest, FindsTrailingId3AfterLargeLeadingMetadata) {
  auto audio = id3Trailer(512 * 1024, false);
  append(audio, withoutInfoFrame());
  expectSameAudio(audio, id3Trailer(64 * 1024, false));
}

TEST_F(Mp3StreamDecoderTest, LeavesTrailerMarkersInsideTheLastFrameIntact) {
  for (const std::string_view marker : {"TAG", "MGIX", "TAG+"}) {
    SCOPED_TRACE(marker);
    auto audio = withoutInfoFrame();
    std::ranges::copy(marker, audio.end() - (marker == "TAG+" ? 227 : 128));
    expectSameAudio(audio, {});
    expectSameAudio(audio, id3v1Tag());
  }
}

TEST_F(Mp3StreamDecoderTest,
       KeepsAudioBeforeStackedTagsDespiteAnEmbeddedTagPlus) {
  auto stacked = apeTag(2000, false);
  append(stacked, mgixTrailer());
  for (auto tag : {mgixTrailer(), apeTag(2000, false), id3Trailer(13, true),
                   id3Trailer(13, false), stacked}) {
    SCOPED_TRACE(tag.size());
    auto audio = withoutInfoFrame();
    std::ranges::copy(std::string_view("TAG+"), audio.end() - 227 + tag.size());
    append(tag, id3v1Tag());
    expectSameAudio(audio, tag);
  }
}

TEST_F(Mp3StreamDecoderTest, PlaysASequentialSourceOfKnownLengthFromTheStart) {
  const auto audio = mp3Fixture();
  EXPECT_EQ(
      decodeMp3(std::make_shared<container_test::BytesInput>(audio, false)),
      codecPcm(audio));
}

TEST_F(Mp3StreamDecoderTest, DoesNotDownloadTheFileTwiceWhenRangeIsIgnored) {
  LocalHttpServer server(mp3file);
  EXPECT_EQ(decodeMp3(std::make_shared<AudioGraphHttpStream>(
                1, server.url("/length-only"), 32768, 4096)),
            codecPcm(mp3Fixture()));
  EXPECT_EQ(server.requestsTo("/length-only"), 1u);
}

TEST_F(Mp3StreamDecoderTest, KeepsASinglePaddedFrameAtTheStartOfTheAudio) {
  auto audio = withoutInfoFrame();
  audio.resize(frameOffsets(audio).at(1));
  expectSameAudio(audio, Bytes(4));
}

TEST_F(Mp3StreamDecoderTest, RecognizesEnhancedId3AfterACutFrame) {
  auto audio = withoutInfoFrame();
  const auto last = frameOffsets(audio).back();
  audio.pop_back();
  auto tagged = audio;
  append(tagged, enhancedId3());
  append(tagged, id3v1Tag());
  audio.resize(last);
  EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(tagged)),
            codecPcm(audio));
}

TEST_F(Mp3StreamDecoderTest, ReplaysASmallFileFromTheTrailerProbe) {
  auto audio = withoutInfoFrame();
  const auto frames = frameOffsets(audio);
  ASSERT_GT(frames.size(), 10u);
  audio.resize(frames[10]);
  auto file = audio;
  append(file, mgixTrailer());
  append(file, id3v1Tag());
  EXPECT_EQ(
      decodeMp3(std::make_shared<container_test::BytesInput>(file, false)),
      codecPcm(audio));
}

TEST_F(Mp3StreamDecoderTest, DoesNotTreatMalformedTrailersAsAudioBoundaries) {
  auto ape = apeTag(2000, false);
  std::fill_n(ape.end() - 20, 4, 0xff);
  auto overlapsAudio = apeTag(2000, false);
  ++overlapsAudio[overlapsAudio.size() - 20];
  auto overlapsZeros = apeTag(2000, false);
  overlapsZeros[overlapsZeros.size() - 20] += 4;
  auto mismatchedHeader = apeTag(2000, true);
  ++mismatchedHeader[12];
  auto id3 = id3Trailer(7, true);
  id3.back() ^= 1;
  auto lyrics = lyricsTag(true);
  lyrics[lyrics.size() - 10] = '9';
  auto musicMatch = musicMatchTag(false, 0, 7936);
  musicMatch[4] = 1;
  for (const auto &tag : {ape, overlapsAudio, overlapsZeros, mismatchedHeader,
                          id3, lyrics, musicMatch, Bytes(256, 'x')}) {
    SCOPED_TRACE(tag.size());
    auto encoded = withoutInfoFrame();
    std::fill_n(encoded.end() - 4, 4, 0);
    append(encoded, tag);
    append(encoded, id3v1Tag());
    Mp3StreamDecoder reader(1, 16384);
    reader.connectTo(std::make_shared<container_test::BytesInput>(encoded));
    container_test::drain(reader);
    EXPECT_EQ(reader.getState().state, AudioGraphNodeState::ERROR);
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesAllAudioBeforeMgixWithOrWithoutId3v1) {
  const auto audio = withoutInfoFrame();
  auto trailer = mgixTrailer();
  expectSameAudio(audio, trailer);
  append(trailer, id3v1Tag());
  expectSameAudio(audio, trailer);
}

TEST_F(Mp3StreamDecoderTest, RejectsATruncatedMgixBeforeId3v1) {
  auto encoded = withoutInfoFrame();
  append(encoded, mgixTrailer());
  encoded.pop_back();
  append(encoded, id3v1Tag());
  decoder->connectTo(std::make_shared<container_test::BytesInput>(encoded));
  EXPECT_FALSE(container_test::drain(*decoder).empty());
  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::ERROR);
}

TEST_F(Mp3StreamDecoderTest, DoesNotAcceptATruncatedTrailerAsNormalEof) {
  auto encoded = withoutInfoFrame();
  auto tag = id3Trailer(7, false);
  tag.pop_back();
  encoded.insert(encoded.end(), tag.begin(), tag.end());
  decoder->connectTo(std::make_shared<container_test::BytesInput>(encoded));
  EXPECT_FALSE(container_test::drain(*decoder).empty());
  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::ERROR);
}

// An interrupted copy ends partway through the last frame, at times with an
// ID3v1 tag written after the cut. What precedes the cut must play and finish.
TEST_F(Mp3StreamDecoderTest, FinishesAFileCutPartwayThroughItsLastFrame) {
  const auto encoded = mp3Fixture();
  const auto frames = frameOffsets(encoded);
  ASSERT_GE(frames.size(), 3u);
  const auto last = frames.back();
  const auto lastBytes = encoded.size() - last;
  const auto decodedUpTo = [&](size_t end) {
    return decodeMp3(std::make_shared<container_test::BytesInput>(
        std::vector(encoded.begin(), encoded.begin() + end)));
  };
  const auto beforeTheCut = decodedUpTo(last);
  ASSERT_FALSE(beforeTheCut.empty());
  // A partial header makes minimp3 refuse the preceding frame too.
  const auto beforeTheLastWholeFrame = decodedUpTo(frames[frames.size() - 2]);
  constexpr size_t headerBytes = 4;
  struct Source {
    const char *name;
    bool knownLength;
    bool id3v1;
  };
  // A broadcast carries no ID3v1, which it couldn't tell from audio anyway.
  for (const auto &[name, knownLength, id3v1] :
       {Source{"file", true, false}, Source{"file with ID3v1", true, true},
        Source{"broadcast", false, false}})
    for (const size_t kept :
         {size_t(2), headerBytes, lastBytes / 2, lastBytes - 1}) {
      SCOPED_TRACE(std::string(name) + ", kept " + std::to_string(kept));
      std::vector cut(encoded.begin(), encoded.begin() + last + kept);
      if (id3v1)
        std::ranges::copy(id3v1Tag(), std::back_inserter(cut));
      EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(
                    cut, knownLength, knownLength)),
                knownLength && kept < headerBytes ? beforeTheLastWholeFrame
                                                  : beforeTheCut);
    }
}

TEST_F(Mp3StreamDecoderTest, ACutLastFrameInAnotherFormatStillErrors) {
  auto encoded = mp3Fixture();
  const auto last = frameOffsets(encoded).back();
  encoded.resize(last + (encoded.size() - last) / 2);
  encoded[last + 3] |= 0xc0; // Mono after stereo, which minimp3 refuses whole.
  decoder->connectTo(std::make_shared<container_test::BytesInput>(encoded));
  EXPECT_FALSE(container_test::drain(*decoder).empty());
  ASSERT_EQ(decoder->getState().state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(decoder->getState().error);
  EXPECT_NE(decoder->getState().error->message.find("MP3 decode failure"),
            std::string::npos);
}

TEST_F(Mp3StreamDecoderTest, PreservesGaplessSamplesWithoutContentLength) {
  const auto reference =
      decodeMp3(std::make_shared<FileInputNode>(1, mp3file));
  ASSERT_EQ(reference.size(), 5u * 44100 * 4);
  LocalHttpServer server(mp3file);
  for (const auto *path : {"/close-delimited", "/refuses-ranges"}) {
    SCOPED_TRACE(path);
    EXPECT_EQ(decodeMp3(std::make_shared<AudioGraphHttpStream>(
                  1, server.url(path), 32768, 4096)),
              reference);
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesGaplessWithLeadingTagsAndShortReads) {
  for (const auto &path : {testFile("silence30.mp3"),
                           std::string(KALINKA_TEST_DATA_DIR) + "/ladder.mp3"}) {
    SCOPED_TRACE(path);
    const auto reference = decodeMp3(std::make_shared<FileInputNode>(1, path));
    const auto encoded = mp3Fixture(path);
    EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(
                  encoded, false, false)),
              reference);
  }
}

TEST_F(Mp3StreamDecoderTest, PreservesGaplessBeforeATrailerWithoutContentLength) {
  const auto reference =
      decodeMp3(std::make_shared<FileInputNode>(1, mp3file));
  auto encoded = mp3Fixture();
  const auto tag = id3Trailer(7, true);
  encoded.insert(encoded.end(), tag.begin(), tag.end());
  EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(
                encoded, false, false)),
            reference);
}

TEST_F(Mp3StreamDecoderTest, ContinuesPastTheXingLengthInABroadcast) {
  auto encoded = mp3Fixture();
  const auto continuation = withoutInfoFrame();
  encoded.insert(encoded.end(), continuation.begin(), continuation.end());
  auto source = std::make_shared<LiveInputNode>(encoded.size());
  ASSERT_EQ(source->bytes.write(encoded.data(), encoded.size()), encoded.size());
  decoder->connectTo(source);
  std::array<uint8_t, 1024> pcm;
  size_t total = 0;
  // The first track's Info header advertises five seconds. More audio follows
  // on the same connection, which deliberately never signals EOF.
  while (total < 6u * 44100 * 4) {
    ASSERT_GT(decoder->waitForDataFor({}, std::chrono::seconds(2), 1), 0u);
    total += decoder->read(pcm.data(), pcm.size());
  }
  EXPECT_EQ(decoder->getState().state, AudioGraphNodeState::STREAMING);
  decoder->disconnect(source);
}

TEST_F(Mp3StreamDecoderTest, AFormatFailureBeforeTheIndexedEndStillErrors) {
  auto encoded = withoutInfoFrame();
  const auto changed = mp3Fixture(std::string(KALINKA_TEST_DATA_DIR) + "/ladder.mp3");
  encoded.insert(encoded.end(), changed.begin(), changed.end());
  decoder->connectTo(std::make_shared<container_test::BytesInput>(encoded));
  EXPECT_FALSE(container_test::drain(*decoder).empty());
  ASSERT_EQ(decoder->getState().state, AudioGraphNodeState::ERROR);
  ASSERT_TRUE(decoder->getState().error);
  EXPECT_NE(decoder->getState().error->message.find("MP3 decode failure"),
            std::string::npos);
}

namespace {
/// Counts what is read of a file, however it is sought.
class CountingInput : public container_test::BytesInput {
public:
  using BytesInput::BytesInput;
  size_t taken = 0;
  size_t read(void *dest, size_t n) override {
    const auto count = BytesInput::read(dest, n);
    taken += count;
    return count;
  }
};

std::vector<uint8_t> repeated(const std::vector<uint8_t> &audio, size_t times) {
  std::vector<uint8_t> file;
  for (size_t i = 0; i < times; ++i)
    file.insert(file.end(), audio.begin(), audio.end());
  return file;
}

/// The fixture's Info frame, stating @p frames in @p bytes, for other audio to
/// follow.
std::vector<uint8_t> infoFrame(uint32_t frames, uint32_t bytes) {
  const auto file = mp3Fixture();
  std::vector<uint8_t> info(file.begin(),
                            file.end() - long(withoutInfoFrame().size()));
  const std::string_view name = "Info";
  const auto tag = std::ranges::search(info, name).begin();
  EXPECT_NE(tag, info.end());
  EXPECT_EQ(tag[7] & 3, 3); // It states both.
  for (int i = 0; i < 4; ++i) {
    tag[8 + i] = uint8_t(frames >> (24 - 8 * i));
    tag[12 + i] = uint8_t(bytes >> (24 - 8 * i));
  }
  return info;
}
} // namespace

TEST_F(Mp3StreamDecoderTest, PreservesAudioWhenAReadSplitsTheLastFrameOrMgix) {
  const auto audio =
      repeated(withoutInfoFrame(mp3Fixture(testFile("silence30.mp3"))), 2);
  const auto frames = frameOffsets(audio);
  const auto boundary = std::ranges::lower_bound(frames, MINIMP3_IO_SIZE);
  ASSERT_NE(boundary, frames.begin());
  ASSERT_NE(boundary, frames.end());
  const auto tag = mgixTrailer();
  ASSERT_LT(MINIMP3_IO_SIZE - *std::prev(boundary), tag.size());
  ASSERT_GT(*boundary, MINIMP3_IO_SIZE);
  for (const auto end : {*std::prev(boundary), *boundary}) {
    SCOPED_TRACE(end);
    std::vector encoded(audio.begin(), audio.begin() + end);
    const auto reference = codecPcm(encoded);
    ASSERT_FALSE(reference.empty());
    append(encoded, tag);
    EXPECT_EQ(decodeMp3(std::make_shared<container_test::BytesInput>(encoded)),
              reference);
  }
}

TEST_F(Mp3StreamDecoderTest, SkipsLargeTagsWhenEstimatingDurationAndSeeking) {
  const auto audio = withoutInfoFrame();
  const auto frames = codecPcm(audio).size() / 4;
  auto stacked = apeTag(2000, true, 192 * 1024);
  append(stacked, mgixTrailer());
  append(stacked, id3v1Tag());
  for (const auto &tag :
       {apeTag(2000, false, 192 * 1024), apeTag(2000, true, 192 * 1024),
        id3Trailer(256 * 1024, true), stacked}) {
    SCOPED_TRACE(tag.size());
    auto tagged = audio;
    append(tagged, tag);
    auto source = std::make_shared<CountingInput>(std::move(tagged));
    Mp3StreamDecoder reader(1, 16384, 3000, Mp3Seek::Estimated);
    reader.connectTo(source);
    const auto left = container_test::drain(reader).size() / 4;
    const auto state = reader.getState();
    reader.disconnect(source);
    ASSERT_EQ(state.state, AudioGraphNodeState::FINISHED);
    ASSERT_TRUE(state.streamInfo);
    EXPECT_TRUE(state.streamInfo->sizeEstimated);
    EXPECT_NEAR(double(state.streamInfo->streamSize), double(frames), 1152);
    EXPECT_NEAR(double(left), double(frames - 3 * 44100), 44100 / 5);
    EXPECT_LT(source->taken, audio.size() + 64 * 1024);
  }
}

TEST_F(Mp3StreamDecoderTest, AnEstimatedSeekReadsNothingBeforeItsPlace) {
  constexpr size_t kTimes = 60, kRate = 44100, kFrame = 4;
  const auto once = withoutInfoFrame();
  const auto audio = repeated(once, kTimes);
  auto tagged = infoFrame(uint32_t(frameOffsets(once).size() * kTimes),
                          uint32_t(audio.size()));
  tagged.insert(tagged.end(), audio.begin(), audio.end());

  for (const auto &file : {audio, tagged}) {
    SCOPED_TRACE(file.size());
    const auto whole = codecPcm(file).size() / kFrame;
    const auto start = whole * 3 / 4;
    Mp3StreamDecoder decoder(1, 16384, start * 1000 / kRate,
                             Mp3Seek::Estimated);
    auto source = std::make_shared<CountingInput>(file);
    decoder.connectTo(source);
    const auto left = container_test::drain(decoder).size() / kFrame;

    EXPECT_EQ(decoder.getState().state, AudioGraphNodeState::FINISHED);
    EXPECT_NEAR(double(left), double(whole - start), kRate / 5);
    // A quarter of it is played, and one look at the start finds its format.
    EXPECT_LT(source->taken, file.size() / 4 + 160 * 1024);
    const auto info = *decoder.getState().streamInfo;
    EXPECT_TRUE(info.sizeEstimated);
    EXPECT_NEAR(double(info.streamSize), double(whole), kRate / 5);
    decoder.disconnect(source);
  }
}

TEST_F(Mp3StreamDecoderTest, AnEstimatedSeekLeavesOutWhatFollowsTheAudio) {
  constexpr size_t kTimes = 60, kFrame = 4;
  const auto once = withoutInfoFrame();
  const auto audio = repeated(once, kTimes);
  auto file = infoFrame(uint32_t(frameOffsets(once).size() * kTimes),
                        uint32_t(audio.size()));
  file.insert(file.end(), audio.begin(), audio.end());
  const auto whole = codecPcm(file).size() / kFrame;
  file.insert(file.end(), audio.size(), 'x'); // A tag with a large picture.

  Mp3StreamDecoder decoder(1, 16384, whole / 2 * 1000 / 44100,
                           Mp3Seek::Estimated);
  auto source = std::make_shared<CountingInput>(file);
  decoder.connectTo(source);
  const auto left = container_test::drain(decoder).size() / kFrame;
  EXPECT_NEAR(double(left), double(whole) / 2, 44100 / 5);
  decoder.disconnect(source);
  EXPECT_LT(source->taken, audio.size());
}

TEST_F(Mp3StreamDecoderTest, IndexesAFileWhoseLengthCannotBeEstimated) {
  constexpr size_t kFrame = 4;
  auto freeFormat = repeated(withoutInfoFrame(), 10);
  for (const auto offset : frameOffsets(freeFormat))
    freeFormat[offset + 2] &= 0x0f; // It states no bitrate.
  const auto whole = codecPcm(freeFormat).size() / kFrame;
  ASSERT_GT(whole, 44100u);

  Mp3StreamDecoder decoder(1, 16384, 1000, Mp3Seek::Estimated);
  auto source = std::make_shared<container_test::BytesInput>(freeFormat);
  decoder.connectTo(source);
  EXPECT_EQ(container_test::drain(decoder).size() / kFrame, whole - 44100);
  EXPECT_FALSE(decoder.getState().streamInfo->sizeEstimated);
  decoder.disconnect(source);
}
