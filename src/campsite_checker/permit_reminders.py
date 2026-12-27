from calendar import monthrange
from datetime import date, datetime, timedelta
import logging

from botocore.exceptions import ClientError

from sierra_permits import PERMIT_NAMES, parse_permit_input


LOG = logging.getLogger(__name__)
YOSEMITE = "445859"
WHITNEY = "445860"
HOOVER = "445856"
SEQUOIA_KINGS_CANYON = "445857"
INYO = "233262"
DISPLAY_NAMES = {**PERMIT_NAMES, YOSEMITE: "Yosemite National Park Wilderness Permits", WHITNEY: "Mt. Whitney"}
WEEKEND_DROPS = "permit_reminder_weekend_drops"
TARGET_REMINDERS = "permit_target_reminders"
REMINDER_TIME = (6, 55)
WALK_UP_WINDOWS = {YOSEMITE: ("1-week release", 7), HOOVER: ("3-day release", 3)}
DEFAULT_WALK_UP = ("2-week walk-up", 14)
WHITNEY_RELEASE = (4, 22)
QUOTA_SEASONS = {INYO: ((5, 1), (11, 1)), HOOVER: ((6, 15), (10, 15)), WHITNEY: ((5, 1), (11, 1))}


def reminder_permit_id(value):
    permit_id = parse_permit_input(value)
    return WHITNEY if permit_id == "233260" else permit_id


def upcoming_targets(config, today):
    return [target for target in config.get(TARGET_REMINDERS, []) if target["entry_date"] >= today.isoformat()]


def _shift_months(day, months):
    year, month = divmod(day.month - 1 + months, 12)
    year, month = day.year + year, month + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def has_upcoming_release(permit_id, entry, now):
    season = QUOTA_SEASONS.get(permit_id)
    if season and not season[0] <= (entry.month, entry.day) <= season[1]:
        return False
    if permit_id == WHITNEY:
        release = date(entry.year, *WHITNEY_RELEASE)
    elif permit_id == SEQUOIA_KINGS_CANYON:
        release = _shift_months(entry, -6)
        if _shift_months(release, 6) < entry:
            release += timedelta(days=1)
    else:
        # When there are two windows, the walk-up window is always later.
        _, days = WALK_UP_WINDOWS.get(permit_id, DEFAULT_WALK_UP)
        release = entry - timedelta(days=days)
    return release > now.date() or (release == now.date() and (now.hour, now.minute) < REMINDER_TIME)


def _release_windows(permit_id, day, rolling):
    if permit_id == YOSEMITE:
        label, days = WALK_UP_WINDOWS[permit_id]
        return {label: (day + timedelta(days=days),)}
    if permit_id == WHITNEY:
        if (day.month, day.day) != WHITNEY_RELEASE:
            return {}
        start, end = (date(day.year, *boundary) for boundary in QUOTA_SEASONS[permit_id])
        return {"Post-lottery release": tuple(start + timedelta(days=i) for i in range((end - start).days + 1))}
    if permit_id == SEQUOIA_KINGS_CANYON:
        return {"6-month rolling": rolling}

    label, days = WALK_UP_WINDOWS.get(permit_id, DEFAULT_WALK_UP)
    windows = {"6-month rolling": rolling, label: (day + timedelta(days=days),)}
    season = QUOTA_SEASONS.get(permit_id)
    if season:
        start, end = season
        return {window: tuple(d for d in dates if start <= (d.month, d.day) <= end)
                for window, dates in windows.items()}
    return windows


def matching_releases(config, day):
    previous = _shift_months(day - timedelta(days=1), 6)
    horizon = _shift_months(day, 6)
    rolling = tuple(previous + timedelta(days=i) for i in range(1, (horizon - previous).days + 1))
    releases = {}

    def add(permit_ids, matches):
        for permit_id in filter(None, map(reminder_permit_id, permit_ids)):
            for window, dates in _release_windows(permit_id, day, rolling).items():
                matched = {entry for entry in dates if matches(entry)}
                if matched:
                    releases.setdefault(permit_id, {}).setdefault(window, set()).update(matched)

    if config.get(WEEKEND_DROPS, True):
        add((favorite["permit_id"] for favorite in config.get("favorite_permits", [])),
            lambda entry: entry.weekday() in (4, 5))
    for target in upcoming_targets(config, day):
        target_date = date.fromisoformat(target["entry_date"])
        add([target["permit_id"]], lambda entry: entry == target_date)
    for search in config.get("searches", []):
        if search.get("search_type") != "permit" or not search.get("enabled", True):
            continue
        try:
            start, end = (datetime.strptime(search[key], "%Y-%m-%d").date() for key in ("start_date", "end_date"))
        except (KeyError, TypeError, ValueError):
            continue
        weekends_only = search.get("weekends_only")
        add(search.get("permits") or search.get("parks", []),
            lambda entry: start <= entry <= end and (not weekends_only or entry.weekday() in (4, 5)))
    return releases


def send_reminders(s3, bucket, user_id, config, day, send_message):
    if not config.get("notification_settings", {}).get("telegram_enabled", True):
        return 0

    sent = 0
    for permit_id, windows in matching_releases(config, day).items():
        key = f"users/permit-release-reminders/{day}/{user_id}/{permit_id}"
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=b"", IfNoneMatch="*")
        except ClientError as error:
            if error.response["Error"]["Code"] in ("PreconditionFailed", "412"):
                continue
            raise

        name = DISPLAY_NAMES.get(permit_id, f"Permit {permit_id}")
        dates = "\n".join(f"{window}: {', '.join(map(str, sorted(days)))}" for window, days in windows.items())
        text = (
            f"🏔️ {name}\nPermit release window opens at 7:00 a.m. Pacific today.\n"
            f"{dates}\nBook: https://www.recreation.gov/permits/{permit_id}/registration"
        )
        # Keep the claim even if Telegram fails: a timed-out request may already have delivered.
        try:
            if (send_message(user_id, text) or {}).get("ok"):
                sent += 1
            else:
                LOG.error("Telegram rejected permit release reminder for %s", key)
        except Exception as error:
            LOG.error("Could not send permit release reminder for %s: %s", key, type(error).__name__)
    return sent
