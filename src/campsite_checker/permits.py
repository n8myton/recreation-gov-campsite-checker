import argparse
from datetime import datetime

from camping import is_weekend
from clients.recreation_client import RecreationClient
from utils.camping_argparser import CampingArgumentParser


def get_permit_information(permit_id, start_date, end_date, division_ids=(), group_size=1):
    if group_size < 1:
        raise ValueError("Group size must be at least 1")

    start = start_date.strftime("%Y-%m-%d")
    end = end_date.strftime("%Y-%m-%d")
    if start > end:
        raise ValueError("End date must be on or after start date")

    division_ids = {str(division_id) for division_id in division_ids}
    available_by_division = {}
    for division_id, dates in RecreationClient.get_permit_availability(
        permit_id, start_date, end_date
    ).items():
        if division_ids and division_id not in division_ids:
            continue
        filtered_dates = {
            date: remaining
            for date, remaining in dates.items()
            if start <= date <= end and remaining >= group_size
        }
        if filtered_dates:
            available_by_division[division_id] = filtered_dates
    return available_by_division


def check_permit(permit_id, start_date, end_date, division_ids=(), group_size=1, weekends_only=False):
    content = RecreationClient.get_permit_content(permit_id)
    division_names = RecreationClient.permit_division_names(content)
    availability = get_permit_information(permit_id, start_date, end_date, division_ids, group_size)
    if weekends_only:
        weekend_availability = {}
        for division_id, dates in availability.items():
            weekend_dates = {
                date: remaining
                for date, remaining in dates.items()
                if is_weekend(datetime.strptime(date, "%Y-%m-%d"))
            }
            if weekend_dates:
                weekend_availability[division_id] = weekend_dates
        availability = weekend_availability
    return len(availability), len(division_names), availability, content["name"], division_names


def generate_permit_human_output(info_by_permit_id, start_date, end_date, show_division_info=True):
    lines = []
    has_availabilities = False
    for permit_id, (current, total, availability, name, division_names) in info_by_permit_id.items():
        has_availabilities |= bool(current)
        emoji = "🏔️" if current else "❌"
        lines.append(f"{emoji} {name} ({permit_id}): {current} of {total} division(s) available")
        if show_division_info:
            for division_id, dates in availability.items():
                lines.append(f"  {division_names.get(division_id, division_id)} ({division_id}):")
                for date, remaining in sorted(dates.items()):
                    lines.append(f"    {date}: {remaining} remaining")

    if has_availabilities:
        heading = f"Wilderness permit availability from {start_date:%Y-%m-%d} to {end_date:%Y-%m-%d}"
    else:
        heading = "No wilderness permits available."
    return "\n".join([heading, *lines]), has_availabilities


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check wilderness permit availability")
    parser.add_argument("--start-date", type=CampingArgumentParser.TypeConverter.date, required=True)
    parser.add_argument("--end-date", type=CampingArgumentParser.TypeConverter.date, required=True)
    parser.add_argument("--permits", nargs="+", required=True)
    parser.add_argument("--division-ids", nargs="+", default=())
    parser.add_argument("--group-size", type=CampingArgumentParser.TypeConverter.positive_int, default=1)
    parser.add_argument("--weekends-only", action="store_true")
    parser.add_argument("--show-division-info", action="store_true")
    args = parser.parse_args()

    if args.start_date > args.end_date:
        parser.error("The end date must be on or after the start date")

    permits = {
        permit_id: check_permit(
            permit_id, args.start_date, args.end_date, args.division_ids, args.group_size, args.weekends_only
        )
        for permit_id in args.permits
    }
    output, _ = generate_permit_human_output(
        permits, args.start_date, args.end_date, args.show_division_info
    )
    print(output)
