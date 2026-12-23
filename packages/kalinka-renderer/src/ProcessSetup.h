#pragma once

#include <optional>
#include <string>

#include "discovery/Discovery.h"

/// The Core a `--server` option names as host:port; none when it is not one.
std::optional<CoreEndpoint> parseServer(const std::string &hostPort);

/**
 * @brief Points the default logger at @p logFile, or at stdout when it is
 * empty.
 *
 * A daemon given no file logs to
 * $KALINKA_PREFIX/var/log/kalinka/<component>.log, having no stdout left.
 * @param component The logger's name.
 */
void setupLogging(const std::string &component, std::string logFile,
                  bool daemon);
