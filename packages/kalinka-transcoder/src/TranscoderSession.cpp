#include "TranscoderSession.h"

#include "StreamServer.h"
#include "kalinka/renderer/v1/renderer.pb.h"
#include "net/Handshake.h"

#include <spdlog/spdlog.h>

namespace renderer_pb = kalinka::renderer::v1;

TranscoderSession::TranscoderSession(std::string coreName, Identity identity,
                                     std::string friendlyName,
                                     uint16_t streamPort, TranscodeStore &store,
                                     Wire wire)
    : coreName(std::move(coreName)), identity(std::move(identity)),
      friendlyName(std::move(friendlyName)), streamPort(streamPort),
      store(store), wire(std::move(wire)) {}

void TranscoderSession::onUp() {
  renderer_pb::Envelope envelope;
  auto &hello = *envelope.mutable_hello();
  introduce(hello, identity, friendlyName,
            renderer_pb::RENDERER_KIND_TRANSCODER);
  hello.set_software_version(KALINKA_TRANSCODER_VERSION);
  auto &transcoder = *hello.mutable_transcoder();
  transcoder.set_stream_port(streamPort);
  for (const auto &scheme : sourceSchemes())
    transcoder.add_uri_schemes(scheme);
  for (const auto &type : outputMediaTypes())
    transcoder.add_output_media_types(type);
  wire.send(serialize(envelope));
}

void TranscoderSession::onMessage(const std::string &data) {
  renderer_pb::Envelope envelope;
  if (!envelope.ParseFromString(data)) {
    spdlog::warn("[{}] Dropping unparseable {}-byte message", coreName,
                 data.size());
    return;
  }
  switch (envelope.payload_case()) {
  case renderer_pb::Envelope::kWelcome:
    spdlog::info("[{}] Registered: server '{}' version {} (protocol v{})",
                 coreName, envelope.welcome().server_name(),
                 envelope.welcome().server_version(),
                 envelope.welcome().protocol_version());
    break;
  case renderer_pb::Envelope::kTranscodeOpen:
    open(envelope);
    break;
  case renderer_pb::Envelope::kTranscodeClose:
    store.close(envelope.transcode_close().transcode_id());
    break;
  case renderer_pb::Envelope::kGoodbye:
    // A Core rejects a transcoder on another machine, and that will not change.
    if (isFinalGoodbye(envelope.goodbye(), coreName) ||
        envelope.goodbye().reason() == renderer_pb::Goodbye::REASON_REJECTED)
      wire.giveUp();
    break;
  default:
    spdlog::debug("[{}] Ignoring message with payload case {}", coreName,
                  static_cast<int>(envelope.payload_case()));
  }
}

void TranscoderSession::onDown() { store.clear(); }

std::string TranscoderSession::shutdownFrame() {
  renderer_pb::Envelope envelope;
  envelope.mutable_goodbye()->set_reason(renderer_pb::Goodbye::REASON_SHUTDOWN);
  return serialize(envelope);
}

void TranscoderSession::open(const renderer_pb::Envelope &message) {
  const auto &id = message.transcode_open().transcode_id();
  const auto opened = parseTranscode(message.transcode_open())
                          .and_then([&](TranscodeRequest request) {
                            return store.open(id, std::move(request));
                          });
  renderer_pb::Envelope reply;
  reply.set_in_reply_to(message.message_id());
  auto &result = *reply.mutable_transcode_open_result();
  result.set_accepted(opened.has_value());
  if (opened) {
    result.set_stream_path(std::string(StreamServer::kStreamPath) + id);
  } else {
    spdlog::warn("[{}] Refusing a transcode: {}", coreName, opened.error());
    result.set_detail(opened.error());
  }
  wire.send(serialize(reply));
}

std::string TranscoderSession::serialize(renderer_pb::Envelope &envelope) {
  envelope.set_message_id(++lastMessageId);
  return envelope.SerializeAsString();
}
