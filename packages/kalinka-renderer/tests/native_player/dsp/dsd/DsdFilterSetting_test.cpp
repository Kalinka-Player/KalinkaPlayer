#include "dsp/dsd/DsdFilterSetting.h"

#include <gtest/gtest.h>

#include <stdexcept>

TEST(DsdFilterSetting, TheSettingNamesAFilterOrAutomatic) {
  EXPECT_EQ(dsdFilterSetting("auto"), std::nullopt);
  EXPECT_EQ(dsdFilterSetting("30k"), DsdFilter::Cut30k);
  EXPECT_EQ(dsdFilterSetting("50k"), DsdFilter::Cut50k);
  EXPECT_EQ(dsdFilterSetting("wide"), DsdFilter::Wide);
  for (const char *value : {"", "40k", "30", "Wide", "AUTO"})
    EXPECT_THROW(dsdFilterSetting(value), std::invalid_argument) << value;
}

TEST(DsdFilterSetting, EachFilterIsNamedForAListener) {
  EXPECT_EQ(dsdFilterText(DsdFilter::Cut30k), "30 kHz filter");
  EXPECT_EQ(dsdFilterText(DsdFilter::Cut50k), "50 kHz filter");
  EXPECT_EQ(dsdFilterText(DsdFilter::Wide), "wide filter");
}

TEST(DsdFilterSetting, AutomaticCutsAt30kHzForDsd64Only) {
  EXPECT_EQ(automaticDsdFilter(2822400), DsdFilter::Cut30k);
  EXPECT_EQ(automaticDsdFilter(3072000), DsdFilter::Cut30k);
  EXPECT_EQ(automaticDsdFilter(5644800), DsdFilter::Cut50k);
  EXPECT_EQ(automaticDsdFilter(12288000), DsdFilter::Cut50k);
}
