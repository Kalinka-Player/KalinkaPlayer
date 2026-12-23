#include <gtest/gtest.h>
#include <unistd.h>

#include <cstdlib>
#include <filesystem>
#include <string>

#include "Identity.h"
#include "ProcessSetup.h"
#include "Protocol.h"
#include "native_player/ScopedEnvironmentVariable.h"
#include "net/Handshake.h"

namespace renderer_pb = kalinka::renderer::v1;

TEST(ParseServer, TakesAHostAndAPort) {
  const auto server = parseServer("box.local:8000");
  ASSERT_TRUE(server);
  EXPECT_EQ(server->host, "box.local");
  EXPECT_EQ(server->port, 8000);
  for (const auto *wrong : {"", "box", ":8000", "box:", "box:0", "box:65536",
                            "box:80x", "box:-1"})
    EXPECT_FALSE(parseServer(wrong)) << wrong;
}

TEST(IdentityTest, EachComponentKeepsAnIdOfItsOwn) {
  auto pattern =
      (std::filesystem::temp_directory_path() / "identity-XXXXXX").string();
  ASSERT_TRUE(mkdtemp(pattern.data()));
  const ScopedEnvironmentVariable prefix("KALINKA_PREFIX", pattern);

  const auto renderer = Identity::load();
  const auto transcoder = Identity::load("transcoder");

  EXPECT_NE(renderer.rendererId, transcoder.rendererId);
  EXPECT_EQ(Identity::load().rendererId, renderer.rendererId);
  EXPECT_EQ(Identity::load("transcoder").rendererId, transcoder.rendererId);
  const std::filesystem::path state = pattern + "/var/lib";
  EXPECT_TRUE(std::filesystem::exists(state / "kalinka-renderer/renderer_id"));
  EXPECT_TRUE(
      std::filesystem::exists(state / "kalinka-transcoder/transcoder_id"));
  std::filesystem::remove_all(pattern);
}

TEST(Handshake, IntroducesWhoeverIsCalling) {
  renderer_pb::Hello hello;
  introduce(hello, {"id", "instance", "machine"}, "Name",
            renderer_pb::RENDERER_KIND_TRANSCODER);
  EXPECT_EQ(hello.protocol_versions().min(), kMinRendererProtocolVersion);
  EXPECT_EQ(hello.protocol_versions().max(), kMaxRendererProtocolVersion);
  EXPECT_EQ(hello.renderer_id(), "id");
  EXPECT_EQ(hello.instance_id(), "instance");
  EXPECT_EQ(hello.friendly_name(), "Name");
  EXPECT_EQ(hello.kind(), renderer_pb::RENDERER_KIND_TRANSCODER);
  EXPECT_EQ(hello.platform().machine_id(), "machine");
  EXPECT_EQ(hello.platform().os(), "linux");
}

TEST(Handshake, OnlySomeGoodbyesAreFinal) {
  renderer_pb::Goodbye goodbye;
  for (const auto reason : {renderer_pb::Goodbye::REASON_REPLACED,
                            renderer_pb::Goodbye::REASON_VERSION_UNSUPPORTED}) {
    goodbye.set_reason(reason);
    EXPECT_TRUE(isFinalGoodbye(goodbye, "core"));
  }
  for (const auto reason : {renderer_pb::Goodbye::REASON_SHUTDOWN,
                            renderer_pb::Goodbye::REASON_REJECTED}) {
    goodbye.set_reason(reason);
    EXPECT_FALSE(isFinalGoodbye(goodbye, "core"));
  }
}
