#include "ControlSession.h"

#include "StreamServer.h"
#include "kalinka/transcoder/v1/transcoder.pb.h"
#include "protocol/AudioMessages.h"

#include <spdlog/spdlog.h>

#include <system_error>
#include <utility>

namespace transcoder_pb = kalinka::transcoder::v1;

namespace {
transcoder_pb::Refused::Reason reasonOf(Refusal::Reason reason) {
  switch (reason) {
  case Refusal::Reason::Unsupported:
    return transcoder_pb::Refused::REASON_UNSUPPORTED;
  case Refusal::Reason::Unreadable:
    return transcoder_pb::Refused::REASON_UNREADABLE;
  case Refusal::Reason::Busy:
    return transcoder_pb::Refused::REASON_BUSY;
  }
  return transcoder_pb::Refused::REASON_UNSPECIFIED;
}

std::string refused(const std::string &id, const Refusal &refusal) {
  spdlog::warn("Refusing a stream: {}", refusal.detail);
  transcoder_pb::Envelope envelope;
  auto &message = *envelope.mutable_refused();
  message.set_stream_id(id);
  message.set_reason(reasonOf(refusal.reason));
  message.set_detail(refusal.detail);
  return envelope.SerializeAsString();
}

std::string ready(uint16_t audioPort) {
  transcoder_pb::Envelope envelope;
  envelope.mutable_ready()->set_audio_port(audioPort);
  return envelope.SerializeAsString();
}

std::string accepted(const std::string &id) {
  transcoder_pb::Envelope envelope;
  auto &message = *envelope.mutable_accepted();
  message.set_stream_id(id);
  message.set_path(std::string(StreamServer::kStreamPath) + id);
  return envelope.SerializeAsString();
}

std::string opened(const std::string &id, OutputCodec codec,
                   const TranscodeDescription &description) {
  transcoder_pb::Envelope envelope;
  auto &message = *envelope.mutable_opened();
  message.set_stream_id(id);
  message.set_media_type(mediaTypeOf(codec));
  audio_messages::fillDecodedFormat(description.source,
                                    *message.mutable_source_format());
  auto &output = *message.mutable_output_format();
  output.set_sample_rate_hz(description.output.sampleRate);
  output.set_channels(description.output.channels);
  output.set_bits_per_sample(description.output.bits);
  if (description.durationMs)
    message.set_duration_ms(*description.durationMs);
  if (description.lastStartOffsetMs)
    message.set_last_start_offset_ms(*description.lastStartOffsetMs);
  audio_messages::fillSignalPath(description.path,
                                 *message.mutable_signal_path());
  return envelope.SerializeAsString();
}

std::string failed(const std::string &id, const std::string &detail) {
  transcoder_pb::Envelope envelope;
  envelope.mutable_failed()->set_stream_id(id);
  envelope.mutable_failed()->set_detail(detail);
  return envelope.SerializeAsString();
}
} // namespace

ControlSession::ControlSession(TranscodeStore &store, Send send,
                               std::chrono::milliseconds unreadLimit)
    : store(store), send(std::move(send)), unreadLimit(unreadLimit) {}

ControlSession::~ControlSession() {
  // All of them before waiting for any.
  for (const auto &[id, opening] : streams)
    store.close(id);
}

void ControlSession::greet(uint16_t audioPort) { send(ready(audioPort)); }

void ControlSession::onMessage(const std::string &data) {
  transcoder_pb::Envelope envelope;
  if (!envelope.ParseFromString(data)) {
    spdlog::warn("Dropping unparseable {}-byte message", data.size());
    return;
  }
  switch (envelope.payload_case()) {
  case transcoder_pb::Envelope::kOpen:
    open(envelope.open());
    break;
  case transcoder_pb::Envelope::kClose:
    close(envelope.close().stream_id());
    break;
  default:
    spdlog::debug("Ignoring message with payload case {}",
                  static_cast<int>(envelope.payload_case()));
  }
}

void ControlSession::open(const transcoder_pb::Open &message) {
  forgetRefused();
  const auto &id = message.stream_id();
  auto request = parseTranscode(message);
  if (!request)
    return send(refused(
        id, {Refusal::Reason::Unsupported, std::move(request.error())}));
  auto taken = store.open(id, std::move(*request),
                          [send = send, id](const std::string &detail) {
                            send(failed(id, detail));
                          });
  if (!taken)
    return send(refused(id, taken.error()));

  (*taken)->willPrepare();
  send(accepted(id));
  try {
    streams[id] = std::jthread([this, id, transcode = std::move(*taken)] {
      try {
        const auto description = transcode->prepare();
        send(opened(id, transcode->request.output.codec, description));
        if (!transcode->awaitReader(unreadLimit)) {
          spdlog::warn("Closing a stream nobody read");
          store.close(id);
          transcode->failed("Nobody read the stream");
        }
      } catch (const Transcode::Cancelled &) {
      } catch (const std::exception &error) {
        store.close(id);
        send(refused(id, {Refusal::Reason::Unreadable, error.what()}));
      }
    });
  } catch (const std::system_error &error) {
    store.close(id);
    send(refused(id, {Refusal::Reason::Busy, error.what()}));
  }
}

void ControlSession::close(const std::string &id) {
  const auto at = streams.find(id);
  if (at == streams.end())
    return;
  store.close(id);
  streams.erase(at);
}

void ControlSession::forgetRefused() {
  std::erase_if(streams, [this](const auto &stream) {
    return !store.find(stream.first);
  });
}
