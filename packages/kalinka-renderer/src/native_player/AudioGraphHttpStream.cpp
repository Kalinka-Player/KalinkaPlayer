#include "AudioGraphHttpStream.h"

#include <curlpp/Info.hpp>
#include <curlpp/Options.hpp>
#include <curlpp/Types.hpp>
#include <curlpp/cURLpp.hpp>
#include <curlpp/internal/CurlHandle.hpp>

#include <boost/algorithm/string.hpp>
#include <charconv>
#include <functional>
#include <pthread.h>

#include "Log.h"

namespace {
const int RETRIES = 3;
// Any less, and a server that sends a few bytes before each stall never fails.
const size_t PROGRESS_THAT_RENEWS_RETRIES = CURL_MAX_WRITE_SIZE;
} // namespace

AudioGraphHttpStream::AudioGraphHttpStream(std::optional<StreamId> streamId,
                                           const std::string &url,
                                           size_t bufferSize, size_t chunkSize,
                                           std::chrono::seconds stallTimeout,
                                           long maxRedirects)
    : AudioGraphNode(streamId), url(url),
      buffer(std::max(bufferSize, static_cast<size_t>(CURL_MAX_WRITE_SIZE))),
      chunkSize(chunkSize),
      stallTimeout(std::max(stallTimeout, std::chrono::seconds::zero())),
      maxRedirects(std::max(maxRedirects, 0L)) {
  if (!multi) {
    throw std::runtime_error("Could not initialize HTTP transfer");
  }
  readerThread =
      std::jthread(std::bind_front(&AudioGraphHttpStream::reader, this));
}

AudioGraphHttpStream::~AudioGraphHttpStream() {
  if (readerThread.joinable()) {
    readerThread.request_stop();
    readerThread.join();
    readerThread = std::jthread();
  }
}

size_t AudioGraphHttpStream::WriteCallback(void *contents, size_t size,
                                           size_t nmemb) {
  size_t sizeWritten = 0;
  size_t totalSize = size * nmemb;

  long responseCode = 0;
  curlpp::Info<CURLINFO_RESPONSE_CODE, long>::get(request, responseCode);
  if (responseCode != 200 && responseCode != 206) {
    spdlog::trace("Skipping data for response code {}", responseCode);
    silentSince = std::chrono::steady_clock::now();
    return totalSize;
  }
  // A 200 carries the file from its first byte, whatever range was asked for.
  if (responseCode == 200) {
    sizeWritten = std::min(bytesToSkip, totalSize);
    bytesToSkip -= sizeWritten;
  }

  if (setStreamingState) {
    curl_off_t micros = 0;
    if (curl_easy_getinfo(request.getHandle(), CURLINFO_STARTTRANSFER_TIME_T,
                          &micros) == CURLE_OK)
      spdlog::info("Audio HTTP response in {} ms at byte {}", micros / 1000,
                   offset.load());
    setState(
        StreamState(AudioGraphNodeState::STREAMING, offset,
                    StreamInfo{.streamType = StreamType::BYTES,
                               .streamSize = contentLength,
                               .prebufferMs = music                   ? 40u
                                              : !lengthKnown && !live ? 1000u
                                                                      : 0u,
                               .music = music,
                               .musicHistoryFrames = music ? musicHistoryFrames : 0}));
    setStreamingState = false;
  }
  auto combinedStopToken =
      combineStopTokens(seekRequestSignal.getStopToken(), readerToken);
  while (sizeWritten < totalSize) {
    auto spaceAvailable = buffer.waitForSpace(combinedStopToken.get_token());
    if (combinedStopToken.get_token().stop_requested()) {
      return 0;
    }
    auto writtenChunkSize =
        buffer.write(static_cast<uint8_t *>(contents) + sizeWritten,
                     std::min(totalSize - sizeWritten, spaceAvailable));
    sizeWritten += writtenChunkSize;
    offset += writtenChunkSize;
  }

  // Set on the way out: waiting for room is not the sender going quiet.
  silentSince = std::chrono::steady_clock::now();
  return sizeWritten;
}

int AudioGraphHttpStream::transferInfoCallback(void *stream, curl_off_t,
                                               curl_off_t, curl_off_t,
                                               curl_off_t) {
  const auto &self = *static_cast<AudioGraphHttpStream *>(stream);
  const bool abort = self.readerToken.stop_requested() ||
                     self.seekRequestSignal.getStopToken().stop_requested() ||
                     self.stalled();
  return abort ? 1 : 0;
}

bool AudioGraphHttpStream::stalled() const {
  // Core can suspend a music producer for the entire time it is paused.
  return !live && !music && stallTimeout > std::chrono::seconds::zero() &&
         std::chrono::steady_clock::now() - silentSince >= stallTimeout;
}

std::string AudioGraphHttpStream::requestError(CURLcode code) const {
  // Libcurl's detailed message can contain credentials from a redirect URL.
  std::string message =
      std::string("Libcurl exception: ") + curl_easy_strerror(code);
  if (code == CURLE_OPERATION_TIMEDOUT && stalled()) {
    message +=
        ": Nothing received for " + std::to_string(stallTimeout.count()) + " s";
  }
  return message;
}

void AudioGraphHttpStream::finishIfDrained() {
  if (buffer.isEof() && buffer.empty() &&
      getState().state != AudioGraphNodeState::ERROR) {
    setState(StreamState(AudioGraphNodeState::FINISHED));
  }
}

size_t AudioGraphHttpStream::headerCallback(char *buffer, size_t size,
                                            size_t nitems) {
  size_t totalSize = size * nitems;
  long responseCode = 0;
  curlpp::Info<CURLINFO_RESPONSE_CODE, long>::get(request, responseCode);
  if (responseCode != 200 && responseCode != 206) {
    return totalSize;
  }
  std::string header(buffer, totalSize);

  // A whole response gives no evidence of seek support without Accept-Ranges.
  if (header.starts_with("HTTP/"))
    acceptRange = responseCode == 206;

  if (header == "\r\n") {
    if (radio) {
      // Some radio proxies advertise a fictitious file length and honour
      // Range by cutting the current broadcast into unrelated byte slices.
      // Discard the ranged response before delivering any of its audio.
      contentLength = 0;
      lengthKnown = false;
      acceptRange = false;
      if (responseCode == 206) {
        restartRadioWithoutRange = true;
        return 0;
      }
    } else if (responseCode == 200 && !lengthKnown) {
      acceptRange = false;
    }
  }

  size_t separator = header.find(':');
  if (separator != std::string::npos) {
    std::string key = header.substr(0, separator);
    std::string value = header.substr(separator + 1);
    boost::algorithm::to_lower(key);
    boost::algorithm::to_lower(value);
    boost::algorithm::trim(key);
    boost::algorithm::trim(value);
    if (key.starts_with("icy-")) {
      radio = true;
    }
    if (!value.empty() && value.back() == '\r') {
      value.pop_back();
    }
    if (key == "content-range") {
      size_t separator = value.find('/');
      if (separator != std::string::npos) {
        value = value.substr(separator + 1);
        if (value != "*") {
          contentLength = std::stoull(value);
          lengthKnown = true;
        }
      }
    }
    if (key == "accept-ranges") {
      acceptRange = (value == "bytes");
    }
    if (key == "x-kalinka-music" && value == "1") {
      music = true;
      acceptRange = false;
    }
    if (key == "x-kalinka-history-frames") {
      const auto end = value.data() + value.size();
      const auto count = std::from_chars(value.data(), end, musicHistoryFrames);
      if (count.ec != std::errc{} || count.ptr != end ||
          musicHistoryFrames > kMaxMusicHistoryFrames)
        return 0;
    }
    if (key == "x-kalinka-live" && value == "1") {
      live = true;
      acceptRange = false;
    }
    if (key == "content-length" && !lengthKnown) {
      if (responseCode == 200) {
        contentLength = std::stoull(value);
        lengthKnown = true;
      }
    }
  }
  return totalSize;
}

std::optional<size_t> AudioGraphHttpStream::refusedSeek(size_t position) const {
  if (acceptRange || !position)
    return std::nullopt;
  const auto downloaded = offset.load();
  return downloaded == position ? size_t(-1) : downloaded;
}

bool AudioGraphHttpStream::handleSeekSignal(size_t position) {
  // The first reply can turn ranges off after seekTo() let the seek through.
  if (const auto refused = refusedSeek(position)) {
    seekRequestSignal.respond(*refused);
    return false;
  }

  buffer.discard();
  if (lengthKnown && position >= contentLength) {
    offset = contentLength;
    finishIfDrained();
  } else {
    buffer.resetEof();
    offset = position;
    setStreamingState = true;
    setState(StreamState(AudioGraphNodeState::PREPARING));
  }
  seekRequestSignal.respond(offset);
  return true;
}

void AudioGraphHttpStream::reader(std::stop_token stopToken) {
  readerToken = stopToken;
  pthread_setname_np(pthread_self(), "HttpStream");
  try {
    setState(StreamState(AudioGraphNodeState::PREPARING));
    while (!stopToken.stop_requested()) {
      readContentChunks(stopToken);
      buffer.setEof();
      finishIfDrained();
      spdlog::debug("Finished reading content");
      std::optional<size_t> seekValue;
      // Reading after a refused seek would fetch the whole stream to skip it.
      do {
        seekValue = seekRequestSignal.waitValue(stopToken);
      } while (seekValue && !handleSeekSignal(*seekValue));
      if (!seekValue) {
        break;
      }
    }
  } catch (curlpp::LibcurlRuntimeError &ex) {
    if (!stopToken.stop_requested()) {
      std::string message = requestError(ex.whatCode());
      spdlog::error(message);
      setState({AudioGraphNodeState::ERROR, StreamError{StreamErrorSource::HTTP_STREAM, message}});
    }
  } catch (std::runtime_error &ex) {
    spdlog::error(ex.what());
    setState({AudioGraphNodeState::ERROR, StreamError{StreamErrorSource::HTTP_STREAM, ex.what()}});
  }
  seekRequestSignal.close(static_cast<size_t>(-1));
  buffer.setEof();
  finishIfDrained();
  spdlog::debug("Reader thread is finished");
}

void AudioGraphHttpStream::readContentChunks(std::stop_token stopToken) {
  using namespace std::placeholders;
  int numRetries = RETRIES;
  bool retriedRadio = false;
  while (!lengthKnown || offset < contentLength) {
    auto seekToPos = seekRequestSignal.getValue();
    if (seekToPos) {
      handleSeekSignal(seekToPos.value());
      continue;
    }

    auto combinedStopToken =
        combineStopTokens(stopToken, seekRequestSignal.getStopToken());

    buffer.waitForSpace(combinedStopToken.get_token(), buffer.capacity() / 2);
    long responseCode = 0;
    if (stopToken.stop_requested()) {
      break;
    }

    if (seekRequestSignal.getStopToken().stop_requested()) {
      continue;
    }

    const size_t requestedFrom = offset;
    try {
      responseCode = readSingleChunk(stopToken);
    } catch (const curlpp::LibcurlRuntimeError &ex) {
      if (stopToken.stop_requested()) {
        break;
      }
      if (seekRequestSignal.getStopToken().stop_requested()) {
        continue;
      }
      if (restartRadioWithoutRange) {
        restartRadioWithoutRange = false;
        if (retriedRadio || offset != 0)
          throw std::runtime_error("Radio server refused a continuous stream");
        retriedRadio = true;
        spdlog::debug("Reading radio as a continuous stream without ranges");
        continue;
      }
      responseCode = -1;
      spdlog::warn("{}", requestError(ex.whatCode()));
      if (ex.whatCode() == CURLE_TOO_MANY_REDIRECTS ||
          ex.whatCode() == CURLE_UNSUPPORTED_PROTOCOL ||
          ex.whatCode() == CURLE_URL_MALFORMAT) {
        throw;
      }
      if (offset - requestedFrom >= PROGRESS_THAT_RENEWS_RETRIES) {
        numRetries = RETRIES;
      }
      if (numRetries == 0 || !acceptRange) {
        spdlog::error("Request failed at offset {}/{} - aborting",
                      offset.load(), contentLength);
        throw;
      } else {
        spdlog::warn("Request failed at offset {}/{} - retrying {} more times",
                     offset.load(), contentLength, numRetries);
        --numRetries;
        continue;
      }
    }

    if (responseCode >= 200 && responseCode < 300) {
      numRetries = RETRIES;
    }

    if (responseCode == 200) {
      break;
    } else if (responseCode == 206) {
      continue;
    } else if (responseCode == 416 && acceptRange && !hasReadHeader &&
               offset == 0) {
      // A live capture refuses every range, a strict server an over-long one.
      spdlog::info("Server refused the first byte range; reading the stream "
                   "without ranges");
      acceptRange = false;
    } else if (responseCode == 416) {
      throw std::runtime_error("Request range not satisfiable, " +
                               std::to_string(offset.load()) + "/" +
                               std::to_string(contentLength) +
                               ", chunk=" + std::to_string(chunkSize));
    } else if (responseCode >= 500 && responseCode < 600 && numRetries > 0 &&
               acceptRange) {
      --numRetries;
      spdlog::warn(
          "HTTP GET request failed with code {}, retrying {} more times",
          responseCode, numRetries);
      std::mutex mutex;
      std::condition_variable_any wakeup;
      std::unique_lock lock(mutex);
      wakeup.wait_for(lock, combinedStopToken.get_token(),
                     std::chrono::seconds(1), [] { return false; });
    } else {
      throw std::runtime_error("HTTP GET request failed with code " +
                               std::to_string(responseCode));
    }
  }
}

int AudioGraphHttpStream::readSingleChunk(std::stop_token stopToken) {
  using namespace std::placeholders;

  request.reset();
  curlpp::options::Url myUrl(url);
  request.setOpt(myUrl);
  // Only this machine can fetch the embedder's private fragment URL.
  if (url.starts_with("http://127.0.0.1:"))
    request.setOpt(curlpp::OptionTrait<std::string, CURLOPT_NOPROXY>("127.0.0.1"));
  // Radio CDNs such as Zeno reject unidentified clients before serving audio.
  request.setOpt(curlpp::options::UserAgent("KalinkaRenderer"));
  request.setOpt(curlpp::options::FollowLocation(true));
  request.setOpt(curlpp::options::MaxRedirs(maxRedirects));
  // Legacy SHOUTcast uses this status line for an otherwise HTTP response.
  // Let curl parse its headers normally and deliver only audio to the decoder.
  request.setOpt(curlpp::options::Http200Aliases({"ICY 200 OK"}));
  request.setOpt(curlpp::OptionTrait<std::string, CURLOPT_REDIR_PROTOCOLS_STR>(
      "http,https"));

  if (acceptRange) {
    const size_t from = offset;
    std::ostringstream range;
    range << from << "-";
    if (chunkSize) {
      const size_t requestSize =
          lengthKnown ? std::min(chunkSize, contentLength - from) : chunkSize;
      range << from + requestSize - 1;
    }
    request.setOpt(new curlpp::options::Range(range.str()));

    spdlog::trace("Requesting range: {}, contentLength={}, offset={}",
                  range.str(), contentLength, from);
  }

  request.setOpt(new curlpp::options::ConnectTimeout(10));
  // Progress callbacks still enforce the stall timeout during an idle poll.
  request.setOpt(new curlpp::options::NoProgress(false));
  curl_easy_setopt(request.getHandle(), CURLOPT_XFERINFOFUNCTION,
                   &AudioGraphHttpStream::transferInfoCallback);
  curl_easy_setopt(request.getHandle(), CURLOPT_XFERINFODATA, this);
  request.setOpt(new curlpp::options::WriteFunction(
      std::bind(&AudioGraphHttpStream::WriteCallback, this, _1, _2, _3)));
  if (!hasReadHeader) {
    request.setOpt(new curlpp::options::HeaderFunction(std::bind(
        &AudioGraphHttpStream::headerCallback, this, std::placeholders::_1,
        std::placeholders::_2, std::placeholders::_3)));
  }
  silentSince = std::chrono::steady_clock::now();
  bytesToSkip = offset;
  try {
    performRequest(stopToken);
  } catch (const curlpp::LibcurlRuntimeError &ex) {
    if (ex.whatCode() == CURLE_ABORTED_BY_CALLBACK && stalled()) {
      throw curlpp::LibcurlRuntimeError(
          "Nothing received for " + std::to_string(stallTimeout.count()) +
              " s",
          CURLE_OPERATION_TIMEDOUT);
    }
    throw;
  }
  long responseCode = 0;
  curlpp::Info<CURLINFO_RESPONSE_CODE, long>::get(request, responseCode);
  // Only a success: a failed request's headers carry no Content-Range.
  if (responseCode >= 200 && responseCode < 300) {
    hasReadHeader = true;
  }
  return responseCode;
}

void AudioGraphHttpStream::performRequest(std::stop_token stopToken) {
  auto check = [](CURLMcode code) {
    if (code != CURLM_OK) {
      throw std::runtime_error(std::string("HTTP transfer failed: ") +
                               curl_multi_strerror(code));
    }
  };
  check(curl_multi_add_handle(multi.get(), request.getHandle()));
  auto remove = [this](CURL *handle) {
    curl_multi_remove_handle(multi.get(), handle);
  };
  // The Easy handle outlives this association with the multi handle.
  std::unique_ptr<CURL, decltype(remove)> attached(request.getHandle(), remove);
  auto cancelled = combineStopTokens(stopToken, seekRequestSignal.getStopToken());
  // Only wakeup may run off the reader thread; destroy it before detaching.
  std::stop_callback wakeup(cancelled.get_token(), [this] {
    curl_multi_wakeup(multi.get());
  });
  int running = 1;
  while (running) {
    if (cancelled.get_token().stop_requested()) {
      throw curlpp::LibcurlRuntimeError("HTTP transfer cancelled",
                                       CURLE_ABORTED_BY_CALLBACK);
    }
    check(curl_multi_perform(multi.get(), &running));
    if (running) {
      check(curl_multi_poll(multi.get(), nullptr, 0, 1000, nullptr));
    }
  }
  // curlpp defers callback exceptions until the transfer's caller returns.
  request.getCurlHandle().throwException();
  int remaining = 0;
  while (auto *message = curl_multi_info_read(multi.get(), &remaining)) {
    if (message->msg == CURLMSG_DONE) {
      if (message->data.result != CURLE_OK) {
        throw curlpp::LibcurlRuntimeError("HTTP transfer failed",
                                         message->data.result);
      }
      return;
    }
  }
  throw std::runtime_error("HTTP transfer ended without a completion result");
}

size_t AudioGraphHttpStream::read(void *data, size_t size) {
  const auto count = buffer.read(data, size);
  finishIfDrained();
  return count;
}

// Also finished here, so whoever finds the end finds the stream FINISHED.
size_t AudioGraphHttpStream::waitForData(std::stop_token stopToken,
                                         size_t size) {
  auto combinedToken =
      combineStopTokens(stopToken, readerThread.get_stop_token());
  const auto count = buffer.waitForData(combinedToken.get_token(), size);
  finishIfDrained();
  return count;
}

size_t AudioGraphHttpStream::waitForDataFor(std::stop_token stopToken,
                                            std::chrono::milliseconds timeout,
                                            size_t size) {
  auto combinedToken =
      combineStopTokens(stopToken, readerThread.get_stop_token());
  const auto count =
      buffer.waitForDataFor(combinedToken.get_token(), timeout, size);
  finishIfDrained();
  return count;
}

size_t AudioGraphHttpStream::seekTo(size_t absolutePosition) {
  if (getState().state == AudioGraphNodeState::ERROR ||
      seekRequestSignal.getValue()) {
    return -1;
  }
  // Sending the seek would stop the transfer, and only a new one could follow.
  if (const auto refused = refusedSeek(absolutePosition))
    return *refused;

  spdlog::trace("AudioGraphHttpStream::seekTo({})", absolutePosition);
  seekRequestSignal.sendValue(absolutePosition);
  auto retVal = seekRequestSignal.getResponse(readerThread.get_stop_token());
  spdlog::trace("AudioGraphHttpStream::seekTo({}) -> {}", absolutePosition,
                retVal);
  return retVal;
}
