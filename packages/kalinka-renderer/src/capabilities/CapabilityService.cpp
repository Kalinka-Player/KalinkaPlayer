#include "CapabilityService.h"

#include <google/protobuf/io/coded_stream.h>
#include <google/protobuf/io/zero_copy_stream_impl_lite.h>

#include <utility>

namespace renderer_pb = kalinka::renderer::v1;

namespace {
std::string serializedForComparison(const renderer_pb::Capabilities &caps) {
  std::string bytes;
  {
    google::protobuf::io::StringOutputStream stream(&bytes);
    google::protobuf::io::CodedOutputStream out(&stream);
    // An unchanged FIR profile may enumerate its rates in a different order.
    out.SetSerializationDeterministic(true);
    caps.SerializeToCodedStream(&out);
  }
  return bytes;
}
} // namespace

CapabilityService::CapabilityService(
    std::vector<std::shared_ptr<const CapabilitySource>> sources)
    : sources_(std::move(sources)),
      announced_(serializedForComparison(current())) {}

renderer_pb::Capabilities CapabilityService::current() const {
  renderer_pb::Capabilities capabilities;
  for (const auto &source : sources_) {
    source->fillCapabilities(capabilities);
  }
  return capabilities;
}

void CapabilityService::addListener(
    std::weak_ptr<CapabilityListener> listener) {
  forgetExpired();
  listeners_.push_back(std::move(listener));
}

void CapabilityService::forgetExpired() {
  std::erase_if(listeners_,
                [](const auto &listener) { return listener.expired(); });
}

void CapabilityService::refresh() {
  const renderer_pb::Capabilities capabilities = current();
  std::string serialized = serializedForComparison(capabilities);
  if (serialized == announced_) {
    return;
  }
  announced_ = std::move(serialized);
  forgetExpired();
  for (const auto &weak : listeners_) {
    if (const auto listener = weak.lock()) {
      listener->onCapabilitiesChanged(capabilities);
    }
  }
}
