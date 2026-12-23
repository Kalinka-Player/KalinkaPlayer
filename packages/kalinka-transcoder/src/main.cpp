#include "Daemon.h"
#include "Identity.h"
#include "ProcessSetup.h"
#include "StreamServer.h"
#include "TranscodeStore.h"
#include "TranscoderSession.h"
#include "net/WsTransport.h"

#include <spdlog/spdlog.h>

#include <boost/asio.hpp>

#include <unistd.h>

#include <charconv>
#include <cstdio>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace asio = boost::asio;

namespace {
struct Options {
  CoreEndpoint server = *parseServer("127.0.0.1:8000");
  uint16_t port = 0;
  unsigned maxStreams = 8;
  std::string name = "Kalinka Transcoder";
  bool daemon = false;
  std::string logFile;
  bool help = false;
};

void usage(const char *program) {
  std::printf(
      "Usage: %s [options]\n"
      "  --server <host:port>  The Core to register with, on this machine\n"
      "                        (default 127.0.0.1:8000)\n"
      "  --port <port>         Serve streams on this port (default: any free\n"
      "                        one, which the Core is told)\n"
      "  --max-streams <n>     Streams running at once (default 8)\n"
      "  --name <name>         Name announced to the Core\n"
      "  --daemon              Detach and run in the background\n"
      "  --log-file <path>     Log to a file (default when daemonized:\n"
      "                        "
      "$KALINKA_PREFIX/var/log/kalinka/transcoder.log)\n"
      "  --help                Show this help\n",
      program);
}

template <typename Number> bool parse(std::string_view text, Number &number) {
  const auto result =
      std::from_chars(text.data(), text.data() + text.size(), number);
  return result.ec == std::errc() && result.ptr == text.data() + text.size();
}

std::optional<Options> parseArgs(int argc, char **argv) {
  Options options;
  for (int i = 1; i < argc; ++i) {
    const std::string_view option = argv[i];
    if (option == "--help" || option == "-h") {
      options.help = true;
      return options;
    }
    if (option == "--daemon") {
      options.daemon = true;
      continue;
    }
    const std::string value = i + 1 < argc ? argv[++i] : "";
    bool valid = !value.empty();
    if (option == "--server") {
      const auto server = parseServer(value);
      valid = server.has_value();
      options.server = server.value_or(options.server);
    } else if (option == "--port") {
      valid = parse(value, options.port);
    } else if (option == "--max-streams") {
      valid = parse(value, options.maxStreams) && options.maxStreams > 0;
    } else if (option == "--name") {
      options.name = value;
    } else if (option == "--log-file") {
      options.logFile = value;
    } else {
      std::fprintf(stderr, "Unknown option '%s'\n", argv[i]);
      return std::nullopt;
    }
    if (!valid) {
      std::fprintf(stderr, "Invalid value '%s' for %s\n", value.c_str(),
                   std::string(option).c_str());
      return std::nullopt;
    }
  }
  return options;
}

int serve(const Options &options) {
  asio::io_context ioc;
  TranscodeStore store;
  StreamServer streams(ioc, store, options.port, options.maxStreams);
  spdlog::info("kalinka-transcoder {} starting: streams on port {} (pid={})",
               KALINKA_TRANSCODER_VERSION, streams.port(), getpid());

  asio::signal_set signals(ioc, SIGINT, SIGTERM);
  int status = 0;
  const auto transport = std::make_shared<WsTransport>(
      ioc, options.server, std::chrono::seconds(1), "/transcoder/ws");
  TranscoderSession session(
      options.server.name, Identity::load("transcoder"), options.name,
      streams.port(), store,
      {.send = [&](std::string data) { transport->send(std::move(data)); },
       .giveUp =
           [&] {
             // Left running it would serve nobody, and look healthy doing it.
             status = 1;
             transport->giveUp();
             signals.cancel();
             streams.stop();
           }});
  transport->bind(
      {.onUp = [&] { session.onUp(); },
       .onMessage = [&](const std::string &data) { session.onMessage(data); },
       .onDown = [&] { session.onDown(); }});
  transport->start();

  signals.async_wait([&](const boost::system::error_code &error, int signal) {
    if (error)
      return;
    spdlog::info("Received signal {}, shutting down", signal);
    transport->stop(session.shutdownFrame());
    streams.stop();
  });
  ioc.run();
  return status;
}
} // namespace

int main(int argc, char **argv) {
  const auto options = parseArgs(argc, argv);
  if (!options || options->help) {
    usage(argv[0]);
    return options ? 0 : 2;
  }
  // Before any thread or socket exists.
  if (options->daemon && !daemonize())
    return 1;
  setupLogging("transcoder", options->logFile, options->daemon);
  try {
    return serve(*options);
  } catch (const std::exception &error) {
    spdlog::error("Cannot start: {}", error.what());
    return 1;
  }
}
