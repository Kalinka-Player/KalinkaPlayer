#include "ProcessSetup.h"

#include <spdlog/sinks/basic_file_sink.h>
#include <spdlog/sinks/stdout_color_sinks.h>
#include <spdlog/spdlog.h>
#include <unistd.h>

#include <charconv>
#include <cstdlib>
#include <filesystem>

#include "native_player/Log.h"

std::optional<CoreEndpoint> parseServer(const std::string &hostPort) {
  const auto colon = hostPort.rfind(':');
  if (colon == std::string::npos || colon == 0)
    return std::nullopt;
  uint16_t port = 0;
  const char *end = hostPort.data() + hostPort.size();
  const auto parsed = std::from_chars(hostPort.data() + colon + 1, end, port);
  if (parsed.ec != std::errc() || parsed.ptr != end || port == 0)
    return std::nullopt;
  return CoreEndpoint{hostPort, hostPort.substr(0, colon), port, hostPort};
}

void setupLogging(const std::string &component, std::string logFile,
                  bool daemon) {
  if (logFile.empty() && daemon) {
    const char *prefix = std::getenv("KALINKA_PREFIX");
    logFile = (std::filesystem::path(prefix && *prefix ? prefix : "/") /
               "var/log/kalinka" / (component + ".log"))
                  .string();
  }
  if (!logFile.empty()) {
    try {
      std::filesystem::create_directories(
          std::filesystem::path(logFile).parent_path());
      spdlog::set_default_logger(spdlog::basic_logger_mt(component, logFile));
    } catch (const std::exception &e) {
      // Daemonized stderr goes to /dev/null anyway; nothing better to do.
      std::fprintf(stderr, "Could not open log file %s: %s\n", logFile.c_str(),
                   e.what());
    }
  } else {
    spdlog::set_default_logger(spdlog::stdout_color_mt(component));
  }
  applyLogPattern(*spdlog::default_logger(),
                  useJournalFormat(!logFile.empty(), STDOUT_FILENO));
  spdlog::set_level(spdlog::level::info);
  spdlog::flush_on(spdlog::level::info);
}
