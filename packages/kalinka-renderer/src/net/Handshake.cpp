#include "Handshake.h"

#include <spdlog/spdlog.h>
#include <sys/utsname.h>

#include "../Protocol.h"

namespace renderer_pb = kalinka::renderer::v1;

void introduce(renderer_pb::Hello &hello, const Identity &identity,
               const std::string &friendlyName,
               renderer_pb::RendererKind kind) {
  hello.mutable_protocol_versions()->set_min(kMinRendererProtocolVersion);
  hello.mutable_protocol_versions()->set_max(kMaxRendererProtocolVersion);
  hello.set_renderer_id(identity.rendererId);
  hello.set_instance_id(identity.instanceId);
  hello.set_friendly_name(friendlyName);
  hello.set_kind(kind);

  renderer_pb::Platform *platform = hello.mutable_platform();
  platform->set_machine_id(identity.machineId);
  utsname u{};
  if (uname(&u) == 0) {
    platform->set_os("linux");
    platform->set_os_version(u.release);
    platform->set_arch(u.machine);
    platform->set_hostname(u.nodename);
  }
}

bool isFinalGoodbye(const renderer_pb::Goodbye &goodbye,
                    const std::string &name) {
  switch (goodbye.reason()) {
  case renderer_pb::Goodbye::REASON_VERSION_UNSUPPORTED:
    spdlog::error("[{}] Server rejected protocol version; giving up: {}", name,
                  goodbye.detail());
    return true;
  case renderer_pb::Goodbye::REASON_REPLACED:
    // Reconnecting would displace the other one back and forth.
    spdlog::error("[{}] Replaced by another connection with the same id; "
                  "giving up (duplicated identity?): {}",
                  name, goodbye.detail());
    return true;
  default:
    spdlog::info("[{}] Server said goodbye (reason {})", name,
                 static_cast<int>(goodbye.reason()));
    return false;
  }
}
