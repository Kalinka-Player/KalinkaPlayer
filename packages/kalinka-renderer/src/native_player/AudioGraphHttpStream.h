#ifndef AUDIO_GRAPH_HTTP_H
#define AUDIO_GRAPH_HTTP_H

#include "AudioGraphNode.h"
#include "ByteRing.h"

#include "Utils.h"
#include <atomic>
#include <chrono>
#include <curlpp/Easy.hpp>
#include <optional>

/**
 * @brief Reads a URL into a buffer on a thread of its own, in ranges where the
 * server allows them, and resumes a failed or stalled request from the byte it
 * stopped at.
 *
 * Follows HTTP(S) redirects up to the configured limit. Each range, retry, or
 * seek starts from the original URL so temporary media URLs can be refreshed.
 *
 * A server that answers 416 to a range from byte 0 before any request has
 * succeeded, as one serving a live capture does, is asked again without a range
 * and read to its end; any other 416 is an error.
 *
 * A stream read without ranges can only be sought back to its start. Any other
 * seek leaves the transfer running and returns the download position, or
 * size_t(-1) if that position would falsely signal success.
 *
 * A stop or a seek wakes the request immediately, even when its sender has
 * gone quiet or the reader is waiting to retry a failed request.
 */
class AudioGraphHttpStream : public AudioGraphOutputNode {
public:
  static constexpr std::chrono::seconds DEFAULT_STALL_TIMEOUT{15};
  static constexpr long DEFAULT_MAX_REDIRECTS = 3;

  /**
   * @param chunkSize Bytes asked for per request; 0 asks for the rest of the
   * stream in one.
   * @param stallTimeout How long a request may go without receiving a byte
   * before it is dropped and resumed from where it stopped; 0 or less waits
   * for as long as the connection lasts. Time spent waiting for room in the
   * buffer, as while paused, does not count.
   * @param maxRedirects Maximum redirects per request; 0 or less disables them.
   */
  AudioGraphHttpStream(std::optional<StreamId> streamId, const std::string &url,
                       size_t bufferSize, size_t chunkSize = 0,
                       std::chrono::seconds stallTimeout = DEFAULT_STALL_TIMEOUT,
                       long maxRedirects = DEFAULT_MAX_REDIRECTS);
  virtual size_t read(void *data, size_t size) override;
  virtual size_t waitForData(std::stop_token stopToken, size_t size) override;
  virtual size_t waitForDataFor(std::stop_token stopToken,
                                std::chrono::milliseconds timeout,
                                size_t size) override;
  virtual size_t seekTo(size_t absolutePosition) override;

  virtual ~AudioGraphHttpStream();

private:
  std::jthread readerThread;
  /// The reader's own stop token, which its callbacks read: the thread object
  /// may still be being assigned when they first run.
  std::stop_token readerToken;
  std::string url;
  ByteRing buffer;
  size_t contentLength = 0;
  bool lengthKnown = false;
  bool live = false;
  bool music = false;
  uint32_t musicHistoryFrames = 0;
  bool radio = false;
  bool restartRadioWithoutRange = false;
  std::atomic<size_t> offset = 0;
  size_t bytesToSkip = 0;
  Signal<size_t> seekRequestSignal;
  size_t chunkSize = 0;
  std::chrono::seconds stallTimeout;
  long maxRedirects;
  std::chrono::steady_clock::time_point silentSince;
  std::atomic<bool> acceptRange = true;
  bool hasReadHeader = false;
  bool setStreamingState = true;

  void reader(std::stop_token token);
  void readContentChunks(std::stop_token token);
  int readSingleChunk(std::stop_token stopToken);
  size_t WriteCallback(void *contents, size_t size, size_t nmemb);
  static int transferInfoCallback(void *stream, curl_off_t, curl_off_t,
                                  curl_off_t, curl_off_t);
  bool stalled() const;
  std::string requestError(CURLcode code) const;
  /// FINISHED once the end is marked and every byte read; an error stays.
  void finishIfDrained();
  size_t headerCallback(char *buffer, size_t size, size_t nitems);

  /// The result of a refused seek, or no value if the seek can proceed.
  std::optional<size_t> refusedSeek(size_t position) const;
  /// @return Whether the seek was taken; a refused one leaves the offset as is.
  bool handleSeekSignal(size_t position);
  void performRequest(std::stop_token stopToken);

  curlpp::Easy request;
  // Keep the connection cache across range requests, retries and seeks.
  std::unique_ptr<CURLM, decltype(&curl_multi_cleanup)> multi{
      curl_multi_init(), &curl_multi_cleanup};
};

#endif
