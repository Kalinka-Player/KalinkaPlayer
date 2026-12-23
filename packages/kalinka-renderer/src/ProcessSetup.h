#pragma once

#include <string>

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
