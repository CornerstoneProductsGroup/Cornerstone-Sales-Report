import unittest
from datetime import date

import pandas as pd

from modules.shared_core import filter_by_holiday_years, filter_by_period_labels, holiday_date


class HolidayCompareTests(unittest.TestCase):
    def test_us_holiday_dates_cover_fixed_and_movable_holidays(self):
        self.assertEqual(holiday_date("Thanksgiving", 2024), date(2024, 11, 28))
        self.assertEqual(holiday_date("Thanksgiving", 2025), date(2025, 11, 27))
        self.assertEqual(holiday_date("Labor Day", 2024), date(2024, 9, 2))
        self.assertEqual(holiday_date("Easter Sunday", 2024), date(2024, 3, 31))
        self.assertEqual(holiday_date("Good Friday", 2024), date(2024, 3, 29))

    def test_holiday_compare_selects_each_years_containing_week(self):
        sales = pd.DataFrame(
            [
                ["2022-07-04", "2022-07-10", "2022-07-10", 20.0],
                ["2022-07-11", "2022-07-17", "2022-07-17", 999.0],
                ["2023-07-03", "2023-07-09", "2023-07-09", 30.0],
                ["2023-07-10", "2023-07-16", "2023-07-16", 999.0],
            ],
            columns=["StartDate", "EndDate", "WeekEnd", "Sales"],
        )

        selected = filter_by_holiday_years(sales, ["2022", "2023"], "Independence Day")
        compared = filter_by_period_labels(selected, ["2022", "2023"], "Holiday")

        self.assertEqual(compared.groupby("HolidayYear")["Sales"].sum().to_dict(), {
            "2022": 20.0,
            "2023": 30.0,
        })
        self.assertEqual(compared.groupby("HolidayYear")["HolidayDate"].first().dt.day.to_dict(), {
            "2022": 4,
            "2023": 4,
        })
        self.assertEqual(len(sales), 4)

    def test_weekend_holiday_uses_prior_weekday_report_week(self):
        sales = pd.DataFrame(
            [
                ["2026-06-22", "2026-06-26", "2026-06-26", 10.0],
                ["2026-06-29", "2026-07-03", "2026-07-03", 25.0],
                ["2026-07-06", "2026-07-10", "2026-07-10", 99.0],
            ],
            columns=["StartDate", "EndDate", "WeekEnd", "Sales"],
        )

        selected = filter_by_holiday_years(sales, ["2026"], "Independence Day")

        self.assertEqual(selected["Sales"].tolist(), [25.0])
        self.assertEqual(selected["HolidayDate"].iloc[0], pd.Timestamp("2026-07-04"))

    def test_week_end_only_data_uses_the_week_ending_on_or_after_holiday(self):
        sales = pd.DataFrame(
            {
                "WeekEnd": pd.to_datetime(["2024-11-24", "2024-12-01"]),
                "Sales": [100.0, 200.0],
            }
        )

        selected = filter_by_holiday_years(sales, ["2024"], "Thanksgiving")

        self.assertEqual(selected["Sales"].tolist(), [200.0])


if __name__ == "__main__":
    unittest.main()
