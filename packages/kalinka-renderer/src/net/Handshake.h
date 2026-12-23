#pragma once

#include <string>

#include "../Identity.h"
#include "kalinka/renderer/v1/renderer.pb.h"

/**
 * @brief The part of Hello that every process registering with a Core states:
 * who it is, the machine it runs on and the protocol versions it speaks.
 */
void introduce(kalinka::renderer::v1::Hello &hello, const Identity &identity,
               const std::string &friendlyName,
               kalinka::renderer::v1::RendererKind kind);

/**
 * @brief Logs a Core's Goodbye.
 * @param name The Core's, for the log.
 * @return Whether connecting again could only end the same way.
 */
bool isFinalGoodbye(const kalinka::renderer::v1::Goodbye &goodbye,
                    const std::string &name);
