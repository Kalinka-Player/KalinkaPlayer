#include "OutputDeviceWatch.h"

#include <spdlog/spdlog.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <fstream>
#include <string_view>
#include <utility>

namespace renderer_pb = kalinka::renderer::v1;

namespace {

// Plugins whose first unnamed argument is the card.
constexpr std::array<std::string_view, 6> kCardFirst{
    "hw", "plughw", "hdmi", "iec958", "sysdefault", "dmix"};

std::string_view trimmed(std::string_view text) {
  const auto space = [](unsigned char c) { return std::isspace(c) != 0; };
  while (!text.empty() && space(text.front()))
    text.remove_prefix(1);
  while (!text.empty() && space(text.back()))
    text.remove_suffix(1);
  return text;
}

std::string_view unquoted(std::string_view text) {
  if (text.size() >= 2 && text.front() == '"' && text.back() == '"')
    return text.substr(1, text.size() - 2);
  return text;
}

bool allDigits(std::string_view text) {
  return !text.empty() && std::all_of(text.begin(), text.end(), [](char c) {
    return std::isdigit(static_cast<unsigned char>(c)) != 0;
  });
}

bool sameDevice(const std::optional<renderer_pb::OutputDevice> &a,
                const std::optional<renderer_pb::OutputDevice> &b) {
  if (a.has_value() != b.has_value())
    return false;
  return !a || a->SerializeAsString() == b->SerializeAsString();
}

} // namespace

std::optional<std::string> soundCardOf(const std::string &pcm) {
  const auto colon = pcm.find(':');
  if (colon == std::string::npos)
    return std::nullopt;
  const std::string_view plugin = std::string_view(pcm).substr(0, colon);
  std::string_view args = std::string_view(pcm).substr(colon + 1);
  std::optional<std::string_view> first;
  bool atFirst = true;
  while (!args.empty()) {
    const auto comma = args.find(',');
    const std::string_view arg = args.substr(0, comma);
    if (arg.starts_with("CARD=")) {
      const std::string_view card = unquoted(arg.substr(5));
      return card.empty() ? std::nullopt
                          : std::optional<std::string>(std::string(card));
    }
    if (atFirst && arg.find('=') == std::string_view::npos)
      first = unquoted(arg);
    atFirst = false;
    args = comma == std::string_view::npos ? std::string_view()
                                           : args.substr(comma + 1);
  }
  if (!first || first->empty() ||
      std::find(kCardFirst.begin(), kCardFirst.end(), plugin) ==
          kCardFirst.end())
    return std::nullopt;
  return std::string(*first);
}

std::optional<std::string> soundCardName(std::istream &cards,
                                         const std::string &card) {
  // " 1 [AUDIO          ]: USB-Audio - SMSL USB AUDIO", then the long name.
  std::string line;
  while (std::getline(cards, line)) {
    const std::string_view row(line);
    const auto open = row.find('[');
    const auto close = row.find("]: ", open);
    if (open == std::string_view::npos || close == std::string_view::npos)
      continue;
    const std::string_view index = trimmed(row.substr(0, open));
    if (!allDigits(index))
      continue;
    const std::string_view id = trimmed(row.substr(open + 1, close - open - 1));
    if (card != id && card != index)
      continue;
    const std::string_view rest = row.substr(close + 3);
    const auto dash = rest.find(" - ");
    return std::string(
        trimmed(dash == std::string_view::npos ? rest : rest.substr(dash + 3)));
  }
  return std::nullopt;
}

OutputDeviceWatch::OutputDeviceWatch(
    boost::asio::io_context &ioc, std::function<std::string()> configuredDevice,
    std::filesystem::path cards, std::chrono::milliseconds interval)
    : timer_(ioc), configuredDevice_(std::move(configuredDevice)),
      cards_(std::move(cards)), interval_(interval) {
  check();
}

std::optional<renderer_pb::OutputDevice> OutputDeviceWatch::look() const {
  const std::optional<std::string> card = soundCardOf(configuredDevice_());
  if (!card)
    return std::nullopt;
  std::ifstream list(cards_);
  if (!list)
    return std::nullopt;
  renderer_pb::OutputDevice device;
  device.set_card_id(*card);
  const std::optional<std::string> name = soundCardName(list, *card);
  device.set_present(name.has_value());
  if (name && !name->empty()) {
    device.set_name(*name);
  } else if (device_ && device_->card_id() == *card) {
    device.set_name(device_->name());
  }
  return device;
}

bool OutputDeviceWatch::check() {
  std::optional<renderer_pb::OutputDevice> seen = look();
  if (sameDevice(seen, device_))
    return false;
  if (seen) {
    spdlog::info("Sound card {} ({}) {}", seen->card_id(),
                 seen->name().empty() ? "not seen yet" : seen->name(),
                 seen->present() ? "is present" : "is missing");
  }
  device_ = std::move(seen);
  return true;
}

void OutputDeviceWatch::start(std::function<void()> onChange) {
  onChange_ = std::move(onChange);
  running_ = true;
  schedule();
}

void OutputDeviceWatch::stop() {
  running_ = false;
  timer_.cancel();
  onChange_ = nullptr;
}

void OutputDeviceWatch::schedule() {
  timer_.expires_after(interval_);
  timer_.async_wait(
      [weak = weak_from_this()](const boost::system::error_code &ec) {
        const auto self = weak.lock();
        // A wait already done when stop() came is not cancelled by it.
        if (ec || !self || !self->running_)
          return;
        // A copy: the call may stop() this, which lets go of the original.
        if (const auto onChange = self->onChange_; self->check() && onChange)
          onChange();
        if (self->running_)
          self->schedule();
      });
}

void OutputDeviceWatch::fillCapabilities(
    renderer_pb::Capabilities &out) const {
  if (device_)
    *out.mutable_output_device() = *device_;
}
