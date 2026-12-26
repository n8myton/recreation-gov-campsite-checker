import json
import unittest
from datetime import datetime
from unittest.mock import patch

import camping
from enums.date_format import DateFormat
from enums.emoji import Emoji
from utils.camping_argparser import CampingArgumentParser


class TestCamping(unittest.TestCase):
    def testGetNumAvailableSites_AggregatesDataForMultipleCampsites(self):
        park_info = {
            "1": [],
            "2": [
                "2022-06-22T00:00:00Z",
                "2022-06-23T00:00:00Z",
                "2022-06-26T00:00:00Z",
            ],
            "3": [
                "2022-06-22T00:00:00Z",
                "2022-06-23T00:00:00Z",
                "2022-06-26T00:00:00Z",
                "2022-06-27T00:00:00Z",
                "2022-06-29T00:00:00Z",
            ],
        }

        _, _, available_dates_by_campsite_id = camping.get_num_available_sites(
            park_info,
            CampingArgumentParser.TypeConverter.date("2022-06-22"),
            CampingArgumentParser.TypeConverter.date("2022-06-23"),
        )

        self.assertFalse(1 in available_dates_by_campsite_id)
        self.assertTrue(2 in available_dates_by_campsite_id)
        self.assertTrue(3 in available_dates_by_campsite_id)

    def testGenerateOutputToHuman_DefaultOutputWithAvailabilities(self):
        start_date = CampingArgumentParser.TypeConverter.date("2022-06-01")
        end_date = CampingArgumentParser.TypeConverter.date("2022-07-01")
        park_name = "SOME PARK"
        park_id = 1
        current = 2
        maximum = 3

        expected = "\n".join(
            [
                """there are campsites available from {start} to {end}!!!""",
                """{emoji} {park_name} ({park_id}): {current} site(s) available out of {maximum} site(s)""",
            ]
        ).format(
            start=start_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            end=end_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            emoji=Emoji.SUCCESS.value,
            park_name=park_name,
            park_id=park_id,
            current=current,
            maximum=maximum,
        )

        info_by_park_id = {
            park_id: (
                current,
                maximum,
                {
                    18621: [{"start": "2022-06-22", "end": "2022-06-23"}],
                    18654: [{"start": "2022-06-22", "end": "2022-06-23"}],
                },
                park_name,
            )
        }
        output, _ = camping.generate_human_output(
            info_by_park_id, start_date, end_date
        )
        self.assertEqual(output, expected)

    def testGenerateOutputToHuman_DefaultOutputWithNoAvailabilities(self):
        start_date = CampingArgumentParser.TypeConverter.date("2022-06-01")
        end_date = CampingArgumentParser.TypeConverter.date("2022-07-01")
        park_name = "SOME PARK"
        park_id = 1
        current = 0
        maximum = 3

        expected = "\n".join(
            [
                """There are no campsites available :(""",
                """{emoji} {park_name} ({park_id}): {current} site(s) available out of {maximum} site(s)""",
            ]
        ).format(
            start=start_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            end=end_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            emoji=Emoji.FAILURE.value,
            park_name=park_name,
            park_id=park_id,
            current=current,
            maximum=maximum,
        )

        info_by_park_id = {park_id: (current, maximum, {}, park_name)}
        output, _ = camping.generate_human_output(
            info_by_park_id, start_date, end_date
        )
        self.assertEqual(output, expected)

    def testGenerateOutputToHuman_SiteOutputWithAvailabilities(self):
        start_date = CampingArgumentParser.TypeConverter.date("2022-06-01")
        end_date = CampingArgumentParser.TypeConverter.date("2022-07-01")
        park_name = "SOME PARK"
        park_id = 1
        current = 2
        maximum = 3
        site_id1 = 1000
        site_id2 = 1001
        site1_date = {"start": "2022-06-22", "end": "2022-06-23"}
        site2_date = {"start": "2022-06-22", "end": "2022-06-23"}

        expected = "\n".join(
            [
                """there are campsites available from {start} to {end}!!!""",
                """{emoji} {park_name} ({park_id}): {current} site(s) available out of {maximum} site(s)""",
                """  * Site {site_id1} is available on the following dates:""",
                """    * {start1} -> {end1}""",
                """  * Site {site_id2} is available on the following dates:""",
                """    * {start2} -> {end2}""",
            ]
        ).format(
            start=start_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            end=end_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            emoji=Emoji.SUCCESS.value,
            park_name=park_name,
            park_id=park_id,
            current=current,
            maximum=maximum,
            site_id1=site_id1,
            site_id2=site_id2,
            start1=site1_date["start"],
            start2=site2_date["start"],
            end1=site1_date["end"],
            end2=site2_date["end"],
        )

        info_by_park_id = {
            park_id: (
                current,
                maximum,
                {site_id1: [site1_date], site_id2: [site2_date]},
                park_name,
            )
        }
        output, _ = camping.generate_human_output(
            info_by_park_id, start_date, end_date, True
        )
        self.assertEqual(output, expected)

    def testGenerateOutputToHuman_SiteOutputWithNoAvailabilities(self):
        start_date = CampingArgumentParser.TypeConverter.date("2022-06-01")
        end_date = CampingArgumentParser.TypeConverter.date("2022-07-01")
        park_name = "SOME PARK"
        park_id = 1
        current = 0
        maximum = 3

        expected = "\n".join(
            [
                """There are no campsites available :(""",
                """{emoji} {park_name} ({park_id}): {current} site(s) available out of {maximum} site(s)""",
            ]
        ).format(
            start=start_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            end=end_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            emoji=Emoji.FAILURE.value,
            park_name=park_name,
            park_id=park_id,
            current=current,
            maximum=maximum,
        )

        info_by_park_id = {park_id: (current, maximum, {}, park_name)}
        output, _ = camping.generate_human_output(
            info_by_park_id, start_date, end_date, True
        )
        self.assertEqual(output, expected)


def july(day):
    return datetime(2026, 7, day)


def nights_available(*days):
    return [
        july(day).strftime(DateFormat.ISO_DATE_FORMAT_RESPONSE.value) for day in days
    ]


class TestMixedSitePlans(unittest.TestCase):
    def test_finds_a_split_within_flexible_dates(self):
        park_info = {"1": nights_available(3), "2": nights_available(4)}
        expected = [{
            "start": "2026-07-03",
            "end": "2026-07-05",
            "switches": 1,
            "legs": [
                {"site_id": 1, "start": "2026-07-03", "end": "2026-07-04"},
                {"site_id": 2, "start": "2026-07-04", "end": "2026-07-05"},
            ],
        }]
        self.assertEqual(
            camping.find_mixed_site_plans(park_info, july(2), july(7), nights=2),
            expected,
        )
        self.assertEqual(
            camping.find_mixed_site_plans(
                park_info, july(2), july(7), nights=2, weekends_only=True
            ),
            expected,
        )

    def test_greedy_uses_fewest_switches_with_no_overlapping_legs(self):
        park_info = {
            "10": nights_available(2, 4, 3, 4),
            "2": nights_available(2, 3, 4),
            "3": nights_available(2),
            "4": nights_available(4, 5),
        }
        [plan] = camping.find_mixed_site_plans(park_info, july(2), july(6))
        self.assertEqual(plan["switches"], 1)
        self.assertEqual(plan["legs"], [
            {"site_id": 2, "start": "2026-07-02", "end": "2026-07-05"},
            {"site_id": 4, "start": "2026-07-05", "end": "2026-07-06"},
        ])

    def test_skips_only_the_windows_that_a_single_site_covers(self):
        park_info = {
            "1": nights_available(2, 3),
            "2": nights_available(3),
            "3": nights_available(4),
        }
        plans = camping.find_mixed_site_plans(park_info, july(2), july(5), nights=2)
        self.assertEqual([(plan["start"], plan["end"]) for plan in plans], [
            ("2026-07-03", "2026-07-05"),
        ])

    def test_weekend_filter_does_not_treat_separate_weekends_as_consecutive(self):
        park_info = {"1": nights_available(4), "2": nights_available(5, 10)}
        self.assertEqual(len(camping.find_mixed_site_plans(
            park_info, july(4), july(11), nights=2
        )), 1)
        self.assertEqual(camping.find_mixed_site_plans(
            park_info, july(4), july(11), nights=2, weekends_only=True
        ), [])

    def test_returns_no_plan_for_empty_data_gaps_or_single_night(self):
        park_info = {"1": nights_available(2), "2": nights_available(4)}
        for info, start, end, nights in [
            ({}, july(2), july(5), 2),
            (park_info, july(2), july(5), 0),
            (park_info, july(2), july(5), 1),
            (park_info, july(5), july(2), None),
        ]:
            with self.subTest(info=info, start=start, end=end, nights=nights):
                self.assertEqual(camping.find_mixed_site_plans(info, start, end, nights), [])

    def test_check_park_keeps_legacy_result_when_not_opted_in(self):
        park_info = {"1": nights_available(3), "2": nights_available(4)}
        with patch.object(camping, "get_park_information", return_value=park_info), patch.object(
            camping.RecreationClient, "get_park_name", return_value="Test Park"
        ):
            standard = camping.check_park(1, july(3), july(5), None)
            mixed = camping.check_park(1, july(3), july(5), None, allow_mixed_sites=True)
        self.assertEqual(standard, (0, 2, {}, "Test Park"))
        self.assertEqual(mixed[:4], standard)
        self.assertEqual(len(mixed[4]), 1)

    def test_human_and_json_include_mixed_plans_with_or_without_single_sites(self):
        plans = camping.find_mixed_site_plans(
            {"1": nights_available(3), "2": nights_available(4)}, july(3), july(5)
        )
        single = {3: [{"start": "2026-07-04", "end": "2026-07-06"}]}
        for sites in ({}, single):
            with self.subTest(sites=sites):
                info = {1: (len(sites), 3, sites, "Test Park", plans)}
                output, available = camping.generate_human_output(info, july(3), july(6), True)
                self.assertTrue(available)
                self.assertIn(
                    f"{Emoji.SUCCESS.value} Test Park (1): {len(sites)} site(s) available "
                    "out of 3 site(s); 1 mixed-site plan(s) available",
                    output,
                )
                self.assertIn("Mixed-site plan 2026-07-03 -> 2026-07-05 (1 switch(es))", output)
                self.assertIn("Site 1: 2026-07-03 -> 2026-07-04", output)
                self.assertIn("Site 2: 2026-07-04 -> 2026-07-05", output)
                if sites:
                    self.assertIn("Site 3 is available", output)
                summary, summary_available = camping.generate_human_output(info, july(3), july(6))
                self.assertTrue(summary_available)
                self.assertNotIn("Site 1:", summary)
                output, available = camping.generate_json_output(info)
                self.assertTrue(available)
                self.assertEqual(json.loads(output), {"1": {
                    **{str(site): dates for site, dates in sites.items()},
                    "mixed_site_plans": plans,
                }})

    def test_empty_mixed_plans_keep_exact_legacy_output(self):
        site_dates = {1: [{"start": "2026-07-03", "end": "2026-07-05"}]}
        legacy = {1: (1, 2, site_dates, "Test Park"), 2: (0, 1, {}, "Other Park")}
        empty = {park: (*info, []) for park, info in legacy.items()}
        json_result = (json.dumps({1: site_dates}), True)
        self.assertEqual(camping.generate_json_output(legacy), json_result)
        self.assertEqual(camping.generate_json_output(empty), json_result)
        self.assertEqual(
            camping.generate_human_output(empty, july(3), july(5), True),
            camping.generate_human_output(legacy, july(3), july(5), True),
        )


if __name__ == "__main__":
    unittest.main()
