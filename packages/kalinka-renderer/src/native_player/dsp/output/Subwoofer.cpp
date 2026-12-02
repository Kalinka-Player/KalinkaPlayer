#include "dsp/output/Subwoofer.h"

#include <algorithm>
#include <numbers>
#include <stdexcept>

Subwoofer::Subwoofer(unsigned cutoffHz) : cutoffHz(cutoffHz) {
  if (cutoffHz < 20 || cutoffHz > 250)
    throw std::invalid_argument(
        "Subwoofer crossover must be between 20 and 250 Hz");
}

void Subwoofer::reset(unsigned rate) {
  if (rate <= 2 * cutoffHz)
    throw std::invalid_argument(
        "Subwoofer crossover must be below half the sample rate");
  const auto set = [&](Branch &branch, peq::Type type) {
    const auto section = peq::stereoSection(
        {type, double(cutoffHz), 0, std::numbers::sqrt2 / 2}, rate);
    branch.cascade.count = branch.history.size();
    std::fill_n(branch.cascade.sections.begin(), branch.cascade.count, section);
    branch.history = {};
  };
  set(mains, peq::Type::HighPass);
  set(bass, peq::Type::LowPass);
}

void Subwoofer::split(double *const *planes, size_t frames) {
  auto *left = planes[0], *right = planes[1], *sub = planes[2];
  for (size_t i = 0; i < frames; ++i)
    sub[i] = 0.5 * left[i] + 0.5 * right[i];
  peq::filter(mains.cascade, mains.history.data(), left, right, frames);
  peq::filter(bass.cascade, bass.history.data(), sub, nullptr, frames);
}
