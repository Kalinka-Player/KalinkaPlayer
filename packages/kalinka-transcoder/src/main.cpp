#include "Daemon.h"
#include "ProcessSetup.h"
#include "StreamServer.h"
#include "TranscodeStore.h"

#include <spdlog/spdlog.h>

#include <boost/asio.hpp>

#include <unistd.h>

#include <charconv>
#include <cstdio>
#include <optional>
#include <string>
#include <string_view>

namespace asio = boost::asio;

namespace {
struct Options {
  uint16_t port = 8010;
  unsigned maxStreams = 8;
  bool daemon = false;
  std::string logFile;
  bool help = false;
};

void usage(const char *program) {
  std::printf(
      "Usage: %s [options]\n"
      "  --port <port>         Listen on this port of 127.0.0.1 (default "
      "8010)\n"
      "  --max-streams <n>     Streams running at once (default 8)\n"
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
    if (option == "--port") {
      valid = parse(value, options.port);
    } else if (option == "--max-streams") {
      valid = parse(value, options.maxStreams) && options.maxStreams > 0;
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

void serve(const Options &options) {
  asio::io_context ioc;
  TranscodeStore store(options.maxStreams);
  StreamServer server(ioc, store, options.port);
  spdlog::info("kalinka-transcoder {} listening on 127.0.0.1:{} (pid={})",
               KALINKA_TRANSCODER_VERSION, server.port(), getpid());

  asio::signal_set signals(ioc, SIGINT, SIGTERM);
  signals.async_wait([&](const boost::system::error_code &error, int signal) {
    if (error)
      return;
    spdlog::info("Received signal {}, shutting down", signal);
    server.stop();
  });
  ioc.run();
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
    serve(*options);
    return 0;
  } catch (const std::exception &error) {
    spdlog::error("Cannot start: {}", error.what());
    return 1;
  }
}
