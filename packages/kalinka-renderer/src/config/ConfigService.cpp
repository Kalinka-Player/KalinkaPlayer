#include "ConfigService.h"

#include <spdlog/spdlog.h>

#include <algorithm>
#include <charconv>
#include <cmath>
#include <functional>

namespace renderer_pb = kalinka::renderer::v1;

namespace {

// Over the shape and the options, never the values: the version tells a Core
// whether the page it is holding still looks like this, and a volume knob
// moving is not a new page.
std::string versionOf(const renderer_pb::ConfigSnapshot &snapshot) {
  std::string blob;
  for (const renderer_pb::ConfigSection &section : snapshot.sections()) {
    blob += section.path() + '\x1f' + section.title() + '\x1e';
    for (const renderer_pb::ConfigField &field : section.fields()) {
      blob += field.path() + '\x1f' + field.title() + '\x1f' +
              std::to_string(field.type()) + '\x1f' +
              std::to_string(field.apply()) + '\x1f' +
              std::to_string(field.importance()) + '\x1f' +
              (field.read_only() ? "1" : "0") + '\x1f' + field.unit() + '\x1f' +
              std::to_string(field.widget()) + '\x1f' +
              std::to_string(field.range().min()) + '\x1f' +
              std::to_string(field.range().max()) + '\x1f' +
              std::to_string(field.range().step()) +
              field.decimal_range().SerializeAsString();
      for (const renderer_pb::ConfigOption &option : field.options()) {
        blob += '\x1f' + option.value();
      }
      blob += '\x1e';
    }
  }
  char hex[17];
  std::snprintf(hex, sizeof(hex), "%016zx", std::hash<std::string>{}(blob));
  return hex;
}

// The section index says which contributor declared the field: sections are
// filled one per contributor, in registration order.
const renderer_pb::ConfigField *
findField(const renderer_pb::ConfigSnapshot &snapshot, const std::string &path,
          int *sectionIndex = nullptr) {
  for (int i = 0; i < snapshot.sections_size(); ++i) {
    for (const renderer_pb::ConfigField &field :
         snapshot.sections(i).fields()) {
      if (field.path() == path) {
        if (sectionIndex != nullptr) {
          *sectionIndex = i;
        }
        return &field;
      }
    }
  }
  return nullptr;
}

}  // namespace

std::optional<double> parseConfigDecimal(std::string_view value) {
  if (value.starts_with('+')) {
    value.remove_prefix(1);
    if (value.starts_with('-'))
      return std::nullopt;
  }
  if (value.empty())
    return std::nullopt;
  double parsed;
  const char *end = value.data() + value.size();
  auto [stop, ec] = std::from_chars(value.data(), end, parsed);
  if (ec != std::errc{} || stop != end || !std::isfinite(parsed))
    return std::nullopt;
  return parsed;
}

bool fieldAccepts(const renderer_pb::ConfigField &field,
                  const std::string &value, std::string &error) {
  if (field.read_only()) {
    error = "read-only setting";
    return false;
  }
  switch (field.type()) {
  case renderer_pb::CONFIG_FIELD_TYPE_ENUM: {
    for (const renderer_pb::ConfigOption &option : field.options()) {
      if (option.value() == value) {
        return true;
      }
    }
    error = field.options().empty() ? "no options available"
                                    : "not one of the offered options";
    return false;
  }
  case renderer_pb::CONFIG_FIELD_TYPE_DECIMAL: {
    const auto parsed = parseConfigDecimal(value);
    if (!parsed ||
        (field.has_decimal_range() && (*parsed < field.decimal_range().min() ||
                                       *parsed > field.decimal_range().max()))) {
      error = "Expected a finite decimal within the declared range";
      return false;
    }
    return true;
  }
  case renderer_pb::CONFIG_FIELD_TYPE_INT: {
    int64_t parsed = 0;
    const char *end = value.data() + value.size();
    auto [stop, ec] = std::from_chars(value.data(), end, parsed);
    if (ec != std::errc{} || stop != end) {
      error = "not a number";
      return false;
    }
    if (field.has_range() &&
        (parsed < field.range().min() || parsed > field.range().max())) {
      error = "must be between " + std::to_string(field.range().min()) +
              " and " + std::to_string(field.range().max());
      return false;
    }
    return true;
  }
  case renderer_pb::CONFIG_FIELD_TYPE_BOOL:
    if (value != "true" && value != "false") {
      error = "expected 'true' or 'false'";
      return false;
    }
    return true;
  default:
    return true;
  }
}

ConfigService::ConfigService(
    std::vector<std::shared_ptr<ConfigContributor>> contributors,
    std::function<void()> onApplied)
    : contributors_(std::move(contributors)),
      onApplied_(std::move(onApplied)) {}

void ConfigService::fillSnapshot(renderer_pb::ConfigSnapshot &out,
                                 bool decimal) const {
  for (const auto &contributor : contributors_) {
    auto &section = *out.add_sections();
    contributor->fillConfig(section);
    if (!decimal)
      for (auto &field : *section.mutable_fields())
        if (field.type() == renderer_pb::CONFIG_FIELD_TYPE_DECIMAL) {
          field.set_type(renderer_pb::CONFIG_FIELD_TYPE_STRING);
          field.clear_decimal_range();
          field.clear_widget();
        }
  }
  out.set_config_version(versionOf(out));
}

void ConfigService::refuse(const renderer_pb::ConfigUpdate &update,
                           renderer_pb::ConfigResult &out,
                           const std::string &reason, bool decimal) const {
  renderer_pb::ConfigSnapshot snapshot;
  fillSnapshot(snapshot, decimal);
  out.set_config_version(snapshot.config_version());
  for (const auto &setting : update.settings()) {
    auto &outcome = *out.add_outcomes();
    outcome.set_path(setting.path());
    outcome.set_error(reason);
    if (const auto *field = findField(snapshot, setting.path()))
      outcome.set_value(field->value());
  }
}

void ConfigService::apply(const renderer_pb::ConfigUpdate &update,
                          renderer_pb::ConfigResult &out,
                          const std::string &profileId,
                          const std::string &profileError, bool decimal,
                          const std::string &firId,
                          const std::string &firError) {
  renderer_pb::ConfigSnapshot before;
  fillSnapshot(before);

  const auto attempt = [&](const renderer_pb::ConfigUpdate::Setting &setting,
                           renderer_pb::ConfigResult::Outcome &outcome) {
    outcome.clear_error();
    int declaredBy = 0;
    const renderer_pb::ConfigField *field =
        findField(before, setting.path(), &declaredBy);
    if (field == nullptr) {
      outcome.set_error("no such setting");
      return false;
    }
    outcome.set_value(field->value());

    std::string error;
    const bool fir = setting.path() == "output.rew_fir_profile";
    if (fir && !firError.empty()) {
      outcome.set_error(firError);
      return false;
    }
    const bool selected = setting.path() == "dsp.profile";
    if (selected && !profileError.empty()) {
      outcome.set_error(profileError);
      return false;
    }
    const bool prepared =
        (selected && !profileId.empty() && setting.value() == profileId) ||
        (fir && !firId.empty() && setting.value() == firId);
    if ((!prepared && !fieldAccepts(*field, setting.value(), error)) ||
        !contributors_[declaredBy]->applyConfig(setting.path(), setting.value(),
                                                error)) {
      outcome.set_error(error);
      return false;
    }
    outcome.set_applied(true);
    if (field->apply() > out.effect()) {
      out.set_effect(field->apply());
    }
    return true;
  };

  std::vector<int> refused;
  bool anyApplied = false;
  for (int i = 0; i < update.settings_size(); ++i) {
    renderer_pb::ConfigResult::Outcome *outcome = out.add_outcomes();
    outcome->set_path(update.settings(i).path());
    if (attempt(update.settings(i), *outcome))
      anyApplied = true;
    else
      refused.push_back(i);
  }
  // Applying one, as direct output does, can lift another's refusal.
  if (anyApplied && !refused.empty()) {
    before.Clear();
    fillSnapshot(before);
    for (const int i : refused)
      attempt(update.settings(i), *out.mutable_outcomes(i));
  }
  for (const int i : refused) {
    const auto &setting = update.settings(i);
    const auto &outcome = out.outcomes(i);
    if (outcome.applied())
      continue;
    if (findField(before, setting.path()) == nullptr)
      spdlog::warn("Refusing config write to unknown setting '{}'",
                   setting.path());
    else
      spdlog::warn("Refusing config write {} = '{}': {}", setting.path(),
                   setting.value(), outcome.error());
  }

  // Re-read: a player may normalise what it was given, and the options may
  // look different once it has been applied.
  renderer_pb::ConfigSnapshot after;
  fillSnapshot(after, decimal);
  for (renderer_pb::ConfigResult::Outcome &outcome : *out.mutable_outcomes()) {
    if (const renderer_pb::ConfigField *field =
            findField(after, outcome.path())) {
      outcome.set_value(field->value());
    }
  }
  out.set_config_version(after.config_version());

  const auto &outcomes = out.outcomes();
  if (onApplied_ && std::any_of(outcomes.begin(), outcomes.end(),
                                [](const auto &o) { return o.applied(); })) {
    onApplied_();
  }
}
