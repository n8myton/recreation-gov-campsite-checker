"""Shared Recreation.gov request limits and S3 caching for both Lambdas."""

import json
import logging
import os
import random
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from notification_history import notification_entry, record_notification

LOG = logging.getLogger(__name__)
PACIFIC = ZoneInfo("America/Los_Angeles")

# Under users/ so the Lambdas' existing S3 object permissions cover it.
PREFIX = "users/_recgov/"
BACKOFF_KEY = "backoff.json"

QUIET_START_HOUR = 23
QUIET_END_HOUR = 6
NEAR_MONTHS = 1  # the current month and the next one
# Slightly under 5 and 30 minutes so a once-a-minute trigger doesn't slip a minute.
NEAR_TTL = 5 * 60 - 30
FAR_TTL = 30 * 60 - 30
MANUAL_TTL = 60
BROWSE_TTL = 5 * 60
STATIC_TTL = 30 * 24 * 60 * 60

SPACING = (1.0, 1.5)
# status: (first wait, longest wait), doubling on each consecutive block
BACKOFF = {429: (5 * 60, 60 * 60), 403: (30 * 60, 6 * 60 * 60)}
DEADLINE_RESERVE = 12  # a request may take 10s, and state still has to be saved

_lock = threading.RLock()
_client_lock = threading.Lock()
_next_request_at = 0.0
_deadline = None
_max_age = None
_backoff = {}
_backoff_loaded = False
_s3 = None


class Unavailable(OSError):
    """A request that was deliberately not sent; safe to retry later."""


class Blocked(Unavailable):
    def __init__(self, status_code, until):
        self.status_code = status_code
        minutes = max(1, round((until - time.time()) / 60))
        super().__init__(f"Recreation.gov returned {status_code}; pausing requests for about {minutes} min")


class Deferred(Unavailable):
    def __init__(self):
        super().__init__("Not enough time left to query Recreation.gov in this run")


def begin(remaining_seconds=None, max_age=None):
    """Start an invocation. max_age=None applies the scheduled polling cadence."""
    global _deadline, _max_age, _backoff_loaded
    _deadline = None if remaining_seconds is None else time.monotonic() + remaining_seconds
    _max_age = max_age
    _backoff_loaded = False


def set_max_age(seconds):
    global _max_age
    _max_age = seconds


def now():
    return datetime.now(PACIFIC)


def today():
    return now().date()


def is_quiet_hours(moment=None):
    hour = (moment or now()).astimezone(PACIFIC).hour
    return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR


def user_is_quiet(config):
    quiet = config.get("settings", {}).get("quiet_hours")
    if not quiet:
        return is_quiet_hours()
    if not quiet.get("enabled", True):
        return False
    hour = now().hour
    start = quiet.get("start_hour", QUIET_START_HOUR)
    end = quiet.get("end_hour", QUIET_END_HOUR)
    return start <= hour < end if start <= end else hour >= start or hour < end


def month_ttl(month):
    if _max_age is not None:
        return _max_age
    current = today()
    months_out = (month.year - current.year) * 12 + month.month - current.month
    return NEAR_TTL if months_out <= NEAR_MONTHS else FAR_TTL


def _client():
    global _s3
    with _client_lock:
        if _s3 is None:
            import boto3
            _s3 = boto3.client("s3")
    return _s3


def _read(key):
    bucket = os.environ.get("CONFIG_BUCKET")
    if not bucket:
        return None
    try:
        return json.loads(_client().get_object(Bucket=bucket, Key=PREFIX + key)["Body"].read())
    except Exception as error:
        LOG.debug("No cached %s: %s", key, type(error).__name__)
        return None


def _write(key, value):
    bucket = os.environ.get("CONFIG_BUCKET")
    if not bucket:
        return
    try:
        _client().put_object(Bucket=bucket, Key=PREFIX + key, Body=json.dumps(value).encode(),
                             ContentType="application/json")
    except Exception as error:
        LOG.warning("Could not cache %s: %s", key, type(error).__name__)


def load(key, ttl):
    entry = _read(key)
    if isinstance(entry, dict) and 0 <= time.time() - entry.get("saved_at", 0) < ttl:
        return entry
    return None


def save(key, **entry):
    _write(key, {**entry, "saved_at": time.time()})


def month_key(kind, resource_id, month):
    return f"{kind}/{resource_id}/{month:%Y-%m}.json"


def load_month(kind, resource_id, month):
    return load(month_key(kind, resource_id, month), month_ttl(month))


def trim_campsites(campsites):
    """Keep only what alerts and the Mini App read from an availability response."""
    fields = ("campsite_id", "campsite_type", "site", "loop", "max_num_people")
    return {
        site_id: {
            **{field: row[field] for field in fields if field in row},
            "availabilities": {
                night: status for night, status in row.get("availabilities", {}).items()
                if status == "Available"
            },
        }
        for site_id, row in campsites.items()
    }


def _backoff_state():
    global _backoff, _backoff_loaded
    if not _backoff_loaded:
        stored = _read(BACKOFF_KEY)
        if isinstance(stored, dict):
            _backoff = stored
        _backoff_loaded = True
    return _backoff


def _check_blocked():
    state = _backoff_state()
    if time.time() < state.get("until", 0):
        raise Blocked(state.get("status"), state["until"])


def get_api_health():
    with _lock:
        stored = _read(BACKOFF_KEY)
        state = stored if isinstance(stored, dict) else _backoff_state()
        active = time.time() < state.get("until", 0)
        status = state.get("status") if active else None
        return {
            "state": {429: "throttled", 403: "blocked"}.get(status, "ok"),
            "status": status, "failures": state.get("failures", 0),
            "retry_until": state.get("until") if active else None,
            "last_ok_at": state.get("last_ok_at"), "last_error_at": state.get("last_error_at"),
        }


def before_request():
    """Refuse while backing off, otherwise wait until the next request is due."""
    global _next_request_at
    with _lock:
        _check_blocked()
        current = time.monotonic()
        send_at = max(current, _next_request_at)
        if _deadline is not None and send_at > _deadline - DEADLINE_RESERVE:
            raise Deferred()
        if send_at > current:
            time.sleep(send_at - current)
        _next_request_at = send_at + random.uniform(*SPACING)


def _retry_after_seconds(value):
    """Retry-After is either a number of seconds or an HTTP date."""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() - time.time()
    except (TypeError, ValueError):
        return 0


def record_response(status, retry_after=None):
    global _backoff
    with _lock:
        state = _backoff_state()
        current = time.time()
        if status == 200:
            stored = _read(BACKOFF_KEY)
            if isinstance(stored, dict):
                state = _backoff = stored
            active = current < state.get("until", 0)
            if (not active and state.get("status")
                or "last_ok_at" not in state or current - state["last_ok_at"] >= BROWSE_TTL):
                _backoff = state.copy() if active else {
                    key: state[key] for key in ("last_error_at",) if key in state
                }
                _backoff["last_ok_at"] = current
                _write(BACKOFF_KEY, _backoff)
            return
        # Requests already in flight when a block starts don't lengthen it.
        if status not in BACKOFF or time.time() < state.get("until", 0):
            return
        first, longest = BACKOFF[status]
        failures = state.get("failures", 0) + 1
        wait = min(first * 2 ** min(failures - 1, 10), longest)
        wait = max(wait, _retry_after_seconds(retry_after))
        _backoff = {
            "status": status, "failures": failures, "until": current + wait, "last_error_at": current,
            "notified": state.get("notified", False) if status == state.get("status") else False,
        }
        if "last_ok_at" in state:
            _backoff["last_ok_at"] = state["last_ok_at"]
        LOG.warning("Recreation.gov returned %s; backing off for %.0f seconds", status, wait)
        # Saved before notifying so a timeout there can't lose the shared pause.
        _write(BACKOFF_KEY, _backoff)
        if not _backoff["notified"] and _notify_api_backoff(status, wait):
            _backoff["notified"] = True
            _write(BACKOFF_KEY, _backoff)


def _notify_api_backoff(status, wait):
    """Tell users once per run of consecutive backoffs of the same kind."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    bucket = os.environ.get("CONFIG_BUCKET")
    if not token or not bucket:
        return False
    reason = "blocking" if status == 403 else "throttling"
    text = (f"⚠️ Recreation.gov is {reason} CampBot's requests ({status}). Availability checks are paused "
            f"and will retry in about {round(wait / 60)} minutes, backing off further if still blocked.")
    try:
        listing = _client().list_objects_v2(Bucket=bucket, Prefix="users/telegram_")
        keys = [item["Key"] for item in listing.get("Contents", [])
                if item["Key"][len("users/telegram_"):-len(".json")].isdigit() and item["Key"].endswith(".json")]
    except Exception as error:
        LOG.error("Could not list users for the API backoff notice: %s", type(error).__name__)
        return False
    sent = False
    for key in keys:
        chat_id = key[len("users/telegram_"):-len(".json")]
        try:
            config = json.loads(_client().get_object(Bucket=bucket, Key=key)["Body"].read())
            if (not config.get("notification_settings", {}).get("telegram_enabled", True)
                or not config.get("settings", {}).get("notifications", {}).get("api_alerts", True)
                or user_is_quiet(config)):
                continue
            data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=3):
                sent = True
            title = "Recreation.gov blocked (403)" if status == 403 else "Recreation.gov throttled (429)"
            record_notification(bucket, chat_id, notification_entry("api", title, text))
        except Exception as error:
            LOG.error("Could not send the API backoff notice to %s: %s", chat_id, type(error).__name__)
    return sent
