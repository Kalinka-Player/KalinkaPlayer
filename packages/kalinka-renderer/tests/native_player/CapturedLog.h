#pragma once

#include <spdlog/sinks/ostream_sink.h>
#include <spdlog/spdlog.h>

#include <memory>
#include <sstream>
#include <string>

/// Takes what the default logger writes for as long as it lives.
class CapturedLog {
public:
  CapturedLog() : previous(spdlog::default_logger()) {
    spdlog::set_default_logger(std::make_shared<spdlog::logger>(
        "captured", std::make_shared<spdlog::sinks::ostream_sink_mt>(out)));
  }
  ~CapturedLog() { spdlog::set_default_logger(previous); }

  CapturedLog(const CapturedLog &) = delete;
  CapturedLog &operator=(const CapturedLog &) = delete;

  std::string str() const { return out.str(); }

private:
  std::ostringstream out;
  std::shared_ptr<spdlog::logger> previous;
};
