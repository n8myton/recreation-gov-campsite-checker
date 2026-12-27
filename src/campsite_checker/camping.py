# -*- coding: utf-8 -*-
#!/usr/bin/env python3

import json
import logging
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import count, groupby

from dateutil import rrule

from clients.recreation_client import RecreationClient
from enums.date_format import DateFormat
from enums.emoji import Emoji
from utils import formatter

if __package__:
    from .utils.camping_argparser import CampingArgumentParser
else:
    from utils.camping_argparser import CampingArgumentParser

LOG = logging.getLogger(__name__)
log_formatter = logging.Formatter(
    "%(asctime)s - %(process)s - %(levelname)s - %(message)s"
)
sh = logging.StreamHandler()
sh.setFormatter(log_formatter)
LOG.addHandler(sh)


def get_park_information(
    park_id, start_date, end_date, campsite_type=None, campsite_ids=(), excluded_site_ids=[], not_before=None
):
    """
    This function consumes the user intent, collects the necessary information
    from the recreation.gov API, and then presents it in a nice format for the
    rest of the program to work with. If the API changes in the future, this is
    the only function you should need to change.

    The only API to get availability information is the `month?` query param
    on the availability endpoint. You must query with the first of the month.
    This means if `start_date` and `end_date` cross a month boundary, we must
    hit the endpoint multiple times.

    The output of this function looks like this:

    {"<campsite_id>": [<date>, <date>]}

    Where the values are a list of ISO 8601 date strings representing dates
    where the campsite is available.

    Notably, the output doesn't tell you which sites are available. The rest of
    the script doesn't need to know this to determine whether sites are available.
    """

    # Get each first of the month for months in the range we care about.
    start_of_month = datetime(start_date.year, start_date.month, 1)
    months = list(
        rrule.rrule(rrule.MONTHLY, dtstart=start_of_month, until=end_date)
    )

    if not_before:
        months = [month for month in months if (month.year, month.month) >= (not_before.year, not_before.month)]

    # Get data for each month.
    api_data = []
    for month_date in months:
        api_data.append(RecreationClient.get_availability(park_id, month_date))

    # Collapse the data into the described output format.
    # Filter by campsite_type if necessary.
    data = {}

    for month_data in api_data:
        for campsite_id, campsite_data in month_data["campsites"].items():
            if campsite_id in excluded_site_ids:
                continue
            available = []
            a = data.setdefault(campsite_id, [])
            for date, availability_value in campsite_data[
                "availabilities"
            ].items():
                if availability_value != "Available":
                    continue

                if (
                    campsite_type
                    and campsite_type != campsite_data["campsite_type"]
                ):
                    continue

                if (
                    len(campsite_ids) > 0
                    and int(campsite_data["campsite_id"]) not in campsite_ids
                ):
                    continue

                available.append(date)
            if available:
                a += available

    return data

def is_weekend(date):
    weekday = date.weekday()

    return weekday == 4 or weekday == 5


def _desired_dates_and_nights(start_date, end_date, nights, weekends_only):
    num_days = (end_date - start_date).days
    dates = [end_date - timedelta(days=i) for i in range(1, num_days + 1)]
    if weekends_only:
        dates = filter(is_weekend, dates)
    dates = set(
        formatter.format_date(
            i, format_string=DateFormat.ISO_DATE_FORMAT_RESPONSE.value
        )
        for i in dates
    )

    if nights not in range(1, num_days + 1):
        nights = num_days
        LOG.debug("Setting number of nights to {}.".format(nights))

    return dates, nights


def get_num_available_sites(
    park_information, start_date, end_date, nights=None, weekends_only=False,
):
    maximum = len(park_information)
    num_available = 0
    dates, nights = _desired_dates_and_nights(
        start_date, end_date, nights, weekends_only
    )

    available_dates_by_campsite_id = defaultdict(list)
    for site, availabilities in park_information.items():
        # List of dates that are in the desired range for this site.
        desired_available = []

        for date in availabilities:
            if date not in dates:
                continue
            desired_available.append(date)

        if not desired_available:
            continue

        appropriate_consecutive_ranges = consecutive_nights(
            desired_available, nights
        )

        if appropriate_consecutive_ranges:
            num_available += 1
            LOG.debug("Available site {}: {}".format(num_available, site))

        for r in appropriate_consecutive_ranges:
            start, end = r
            available_dates_by_campsite_id[int(site)].append(
                {"start": start, "end": end}
            )

    return num_available, maximum, available_dates_by_campsite_id


def consecutive_nights(available, nights):
    """
    Returns a list of dates from which you can start that have
    enough consecutive nights.

    If there is one or more entries in this list, there is at least one
    date range for this site that is available.
    """
    ordinal_dates = [
        datetime.strptime(
            dstr, DateFormat.ISO_DATE_FORMAT_RESPONSE.value
        ).toordinal()
        for dstr in available
    ]
    c = count()

    consecutive_ranges = list(
        list(g) for _, g in groupby(ordinal_dates, lambda x: x - next(c))
    )

    long_enough_consecutive_ranges = []
    for r in consecutive_ranges:
        # Skip ranges that are too short.
        if len(r) < nights:
            continue
        for start_index in range(0, len(r) - nights + 1):
            start_nice = formatter.format_date(
                datetime.fromordinal(r[start_index]),
                format_string=DateFormat.INPUT_DATE_FORMAT.value,
            )
            end_nice = formatter.format_date(
                datetime.fromordinal(r[start_index + nights - 1] + 1),
                format_string=DateFormat.INPUT_DATE_FORMAT.value,
            )
            long_enough_consecutive_ranges.append((start_nice, end_nice))

    return long_enough_consecutive_ranges


def find_mixed_site_plans(
    park_information, start_date, end_date, nights=None, weekends_only=False,
):
    """Find a minimum-switch stay for each window not covered by one site.

    Adapted from Quinn Murphy (quinn1652), Apache-2.0:
    https://github.com/quinn1652/recreation-gov-campsite-checker/commit/cd48c3efa646f81ea27925db0315c74094e46c11
    """
    dates, nights = _desired_dates_and_nights(
        start_date, end_date, nights, weekends_only
    )
    if nights <= 1:
        return []

    ordinals = {
        date: datetime.strptime(
            date, DateFormat.ISO_DATE_FORMAT_RESPONSE.value
        ).toordinal()
        for date in dates
    }
    desired_ordinals = set(ordinals.values())
    segments = []
    for site, availabilities in park_information.items():
        available = sorted(
            {ordinals[date] for date in availabilities if date in ordinals}
        )
        index = count()
        for _, run in groupby(available, lambda day: day - next(index)):
            run = list(run)
            segments.append((run[0], run[-1] + 1, int(site)))

    def format_day(day):
        return datetime.fromordinal(day).strftime(DateFormat.INPUT_DATE_FORMAT.value)

    plans = []
    for win_start in sorted(desired_ordinals):
        win_end = win_start + nights
        if not all(day in desired_ordinals for day in range(win_start, win_end)):
            continue
        if any(start <= win_start and end >= win_end for start, end, _ in segments):
            continue

        legs = []
        cur = win_start
        while cur < win_end:
            reach, site = max(
                (
                    (min(end, win_end), -site_id)
                    for start, end, site_id in segments
                    if start <= cur < end
                ),
                default=(cur, 0),
            )
            if reach == cur:
                break
            legs.append({
                "site_id": -site,
                "start": format_day(cur),
                "end": format_day(reach),
            })
            cur = reach

        if cur == win_end:
            plans.append({
                "start": format_day(win_start),
                "end": format_day(win_end),
                "switches": len(legs) - 1,
                "legs": legs,
            })

    return plans


def check_park(
    park_id, start_date, end_date, campsite_type, campsite_ids=(), nights=None, weekends_only=False, excluded_site_ids=[],
    allow_mixed_sites=False, not_before=None,
):
    park_information = get_park_information(
        park_id, start_date, end_date, campsite_type, campsite_ids, excluded_site_ids=excluded_site_ids,
        not_before=not_before,
    )
    if LOG.isEnabledFor(logging.DEBUG):
        LOG.debug(
            "Information for park %s: %s", park_id, json.dumps(park_information, indent=2)
        )
    park_name = RecreationClient.get_park_name(park_id)
    current, maximum, availabilities_filtered = get_num_available_sites(
        park_information, start_date, end_date, nights=nights, weekends_only=weekends_only,
    )
    result = (current, maximum, availabilities_filtered, park_name)
    if allow_mixed_sites:
        mixed_plans = find_mixed_site_plans(
            park_information, start_date, end_date, nights=nights,
            weekends_only=weekends_only,
        )
        return (*result, mixed_plans)
    return result


def generate_human_output(
    info_by_park_id, start_date, end_date, gen_campsite_info=False
):
    out = []
    has_availabilities = False
    for park_id, info in info_by_park_id.items():
        current, maximum, available_dates_by_site_id, park_name, *extra = info
        mixed_plans = extra[0] if extra else []
        if current or mixed_plans:
            emoji = Emoji.SUCCESS.value
            has_availabilities = True
        else:
            emoji = Emoji.FAILURE.value

        summary = (
            "{emoji} {park_name} ({park_id}): {current} site(s) available out of {maximum} site(s)".format(
                emoji=emoji,
                park_name=park_name,
                park_id=park_id,
                current=current,
                maximum=maximum,
            )
        )
        if mixed_plans:
            summary += f"; {len(mixed_plans)} mixed-site plan(s) available"
        out.append(summary)

        if gen_campsite_info:
            for plan in mixed_plans:
                out.append(
                    f"  * Mixed-site plan {plan['start']} -> {plan['end']} "
                    f"({plan['switches']} switch(es)):"
                )
                for leg in plan["legs"]:
                    out.append(f"    * Site {leg['site_id']}: {leg['start']} -> {leg['end']}")

        # Displays campsite ID and availability dates.
        if gen_campsite_info and available_dates_by_site_id:
            for site_id, dates in available_dates_by_site_id.items():
                out.append(
                    "  * Site {site_id} is available on the following dates:".format(
                        site_id=site_id
                    )
                )
                for date in dates:
                    out.append(
                        "    * {start} -> {end}".format(
                            start=date["start"], end=date["end"]
                        )
                    )

    if has_availabilities:
        out.insert(
            0,
            "there are campsites available from {start} to {end}!!!".format(
                start=start_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
                end=end_date.strftime(DateFormat.INPUT_DATE_FORMAT.value),
            ),
        )
    else:
        out.insert(0, "There are no campsites available :(")
    return "\n".join(out), has_availabilities


def generate_json_output(info_by_park_id):
    availabilities_by_park_id = {}
    has_availabilities = False
    for park_id, info in info_by_park_id.items():
        current, _, available_dates_by_site_id, _, *extra = info
        mixed_plans = extra[0] if extra else []
        if current or mixed_plans:
            has_availabilities = True
            if mixed_plans:
                availabilities_by_park_id[park_id] = {
                    **available_dates_by_site_id,
                    "mixed_site_plans": mixed_plans,
                }
            else:
                availabilities_by_park_id[park_id] = available_dates_by_site_id

    return json.dumps(availabilities_by_park_id), has_availabilities


def remove_comments(lines: list[str]) -> list[str]:
    new_lines = []
    for line in lines:
        if line.startswith("#"):  # Deal with comment as the first character
            continue

        line = line.split(" #")[0]
        stripped = line.strip()
        if stripped != "":
            new_lines.append(stripped)

    return new_lines


def main(parks, json_output=False):
    excluded_site_ids = []

    if args.exclusion_file:
        with open(args.exclusion_file, "r") as f:
            excluded_site_ids = f.readlines()
            excluded_site_ids = [l.strip() for l in excluded_site_ids]
            excluded_site_ids = remove_comments(excluded_site_ids)

    info_by_park_id = {}
    for park_id in parks:
        info_by_park_id[park_id] = check_park(
            park_id,
            args.start_date,
            args.end_date,
            args.campsite_type,
            args.campsite_ids,
            nights=args.nights,
            weekends_only=args.weekends_only,
            excluded_site_ids=excluded_site_ids,
            allow_mixed_sites=args.allow_mixed_sites,
        )

    if json_output:
        output, has_availabilities = generate_json_output(info_by_park_id)
    else:
        output, has_availabilities = generate_human_output(
            info_by_park_id,
            args.start_date,
            args.end_date,
            args.show_campsite_info,
        )
    print(output)
    return has_availabilities


if __name__ == "__main__":
    parser = CampingArgumentParser()
    args = parser.parse_args()

    if args.debug:
        LOG.setLevel(logging.DEBUG)

    main(args.parks, json_output=args.json_output)
