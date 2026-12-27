from calendar import monthrange
from datetime import date, datetime, time, timedelta
import logging

from botocore.exceptions import ClientError

from recgov import PACIFIC
from sierra_permits import PERMIT_NAMES, parse_permit_input


LOG = logging.getLogger(__name__)
RULE_NAME = "campbot-permit-release-reminders"


def is_reminder_event(event):
    return (
        event.get("source") == "aws.events"
        and event.get("detail-type") == "Scheduled Event"
        and any(isinstance(arn, str) and arn.endswith(f":rule/{RULE_NAME}")
                for arn in event.get("resources") or ())
    )


def reminder_day(event, now=None):
    now = (now or datetime.now(PACIFIC)).astimezone(PACIFIC)
    try:
        scheduled = datetime.fromisoformat(event["time"].replace("Z", "+00:00"))
        if scheduled.tzinfo is None:
            return None
        scheduled = scheduled.astimezone(PACIFIC)
    except (KeyError, AttributeError, ValueError):
        return None
    if scheduled == datetime.combine(now.date(), time(6, 55), PACIFIC) and scheduled <= now < (
        scheduled + timedelta(minutes=5)
    ):
        return scheduled.date()
    return None


def _six_month_horizon(day):
    year, month = divmod(day.month - 1 + 6, 12)
    year, month = day.year + year, month + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def matching_releases(config, day):
    previous = _six_month_horizon(day - timedelta(days=1))
    horizon = _six_month_horizon(day)
    windows = {
        "6-month rolling": [previous + timedelta(days=offset) for offset in range(1, (horizon - previous).days + 1)],
        "2-week walk-up": [day + timedelta(days=14)],
    }
    releases = {}

    def add(permit_ids, window, dates):
        for permit_id in filter(None, map(parse_permit_input, permit_ids)):
            releases.setdefault(permit_id, {}).setdefault(window, set()).update(dates)

    for window, dates in windows.items():
        if not dates:
            continue
        add(config.get("favorite_permits", []), window, dates)
        for search in config.get("searches", []):
            if search.get("search_type") != "permit" or not search.get("enabled", True):
                continue
            try:
                start, end = (date.fromisoformat(search[key]) for key in ("start_date", "end_date"))
            except (KeyError, TypeError, ValueError):
                continue
            matched = [day for day in dates if start <= day <= end and
                       (not search.get("weekends_only") or day.weekday() in (4, 5))]
            if matched:
                add(search.get("permits") or search.get("parks", []), window, matched)
    return releases


def send_reminders(s3, bucket, user_id, config, day, send_message):
    if not config or not config.get("permit_release_reminders") or not config.get(
        "notification_settings", {}
    ).get("telegram_enabled", True):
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

        name = PERMIT_NAMES.get(permit_id, f"Permit {permit_id}")
        dates = "\n".join(f"{window}: {', '.join(map(str, sorted(days)))}" for window, days in windows.items())
        text = (
            f"🏔️ {name}\nPermit release window opens at 7:00 a.m. Pacific today.\n"
            f"{dates}\nBook: https://www.recreation.gov/permits/{permit_id}/registration"
        )
        # Keep the claim even if Telegram fails: a timed-out request may already have delivered.
        try:
            if send_message(user_id, text).get("ok"):
                sent += 1
            else:
                LOG.error("Telegram rejected permit release reminder for %s", key)
        except Exception as error:
            LOG.error("Could not send permit release reminder for %s: %s", key, type(error).__name__)
    return sent
