#pragma once

#include <boost/asio/io_context.hpp>
#include <boost/asio/steady_timer.hpp>

#include <chrono>
#include <filesystem>
#include <functional>
#include <istream>
#include <memory>
#include <optional>
#include <string>

#include "CapabilityService.h"

/// The sound card an ALSA PCM name plays through: the CARD= of
/// "hw:CARD=AUDIO,DEV=0", or the first argument of "hw:1,0" or "plughw:AUDIO".
/// nullopt for a name that reaches no card by itself, such as "default".
std::optional<std::string> soundCardOf(const std::string &pcm);

/// The name of @p card, by its id or its index, in the kernel's list of sound
/// cards (/proc/asound/cards). nullopt when the list does not hold it.
std::optional<std::string> soundCardName(std::istream &cards,
                                         const std::string &card);

/**
 * @brief Whether the sound card the configured output plays through is there.
 *
 * Reads the kernel's list of sound cards on a timer and never opens a device,
 * so a USB DAC that sleeps is not woken to be counted. The card's name is the
 * one last seen, so a card that has gone is still named.
 *
 * Says nothing when the configured output names no card, or when the kernel
 * keeps no list to read, as in a container that hides it.
 *
 * @note Lives on the io_context thread; no locking.
 */
class OutputDeviceWatch
    : public CapabilitySource,
      public std::enable_shared_from_this<OutputDeviceWatch> {
public:
  /**
   * @param configuredDevice The ALSA PCM the player is set to play through,
   *                         asked on the io_context thread.
   * @param cards            The kernel's list of sound cards.
   * @param interval         How often start() looks again.
   */
  OutputDeviceWatch(boost::asio::io_context &ioc,
                    std::function<std::string()> configuredDevice,
                    std::filesystem::path cards = "/proc/asound/cards",
                    std::chrono::milliseconds interval =
                        std::chrono::seconds(2));

  /// Look again now, as after the configured device changed.
  /// @return Whether what fillCapabilities() states moved.
  bool check();

  /// Look every interval until stop(), calling @p onChange whenever what this
  /// states moved. Requires ownership by a shared_ptr.
  void start(std::function<void()> onChange);

  /// No further looks, so the io_context can run out of work; what start()
  /// was given is let go.
  void stop();

  /// Fills `output_device` alone.
  void
  fillCapabilities(kalinka::renderer::v1::Capabilities &out) const override;

private:
  std::optional<kalinka::renderer::v1::OutputDevice> look() const;
  void schedule();

  boost::asio::steady_timer timer_;
  std::function<std::string()> configuredDevice_;
  std::filesystem::path cards_;
  std::chrono::milliseconds interval_;
  std::function<void()> onChange_;
  bool running_ = false;
  std::optional<kalinka::renderer::v1::OutputDevice> device_;
};
