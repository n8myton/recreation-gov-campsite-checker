"""Search manager for the Telegram Mini App."""

import base64
import hashlib
import hmac
import json
import pkgutil
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode
from urllib.request import Request, urlopen

import access_control
import recgov
from clients.recreation_client import RecreationClient, RecreationRequestError
from notification_history import load_notifications
from permit_reminders import (
    DISPLAY_NAMES, TARGET_REMINDERS, WEEKEND_DROPS, has_upcoming_release, reminder_permit_id, upcoming_targets,
)
from sierra_permits import fetch_permit_divisions, parse_permit_input, search_permits


RECREATION_URL = "https://www.recreation.gov"
AVAILABILITY_ERROR = "Couldn't load live availability from Recreation.gov. Try again shortly."
CAMP_ALERT_DEFAULTS = {"enabled": False, "weeks": 12}
PERMIT_ALERT_DEFAULTS = {**CAMP_ALERT_DEFAULTS, "group_size": 2}
SETTINGS_DEFAULTS = {
    "theme": "system",
    "quiet_hours": {"enabled": True, "start_hour": recgov.QUIET_START_HOUR, "end_hour": recgov.QUIET_END_HOUR},
    "default_group_size": 2,
    "notifications": {"api_alerts": True, "error_alerts": True},
}
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Telegram-Init-Data",
}


def validate_telegram_init_data(init_data: str, bot_token: str, max_age_seconds: int = 86400) -> dict:
    if not init_data or not bot_token:
        raise ValueError("Open the search manager in Telegram to continue.")
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    fields = dict(pairs)
    received_hash = fields.pop("hash", "")
    if len(fields) != len(pairs) - 1 or not re.fullmatch(r"[0-9a-f]{64}", received_hash):
        raise ValueError("Invalid Telegram session.")

    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("Invalid Telegram session.")

    try:
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"])
    except (KeyError, ValueError) as error:
        raise ValueError("Invalid Telegram session.") from error
    age = time.time() - auth_date
    if not 0 <= age <= max_age_seconds:
        raise ValueError("Telegram session expired or invalid. Reopen the search manager.")
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise ValueError("Invalid Telegram user.")
    return user


def fetch_json(request, timeout):
    recgov.before_request()
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as error:
        recgov.record_response(error.code, error.headers.get("Retry-After") if error.headers else None)
        raise
    recgov.record_response(200)
    return payload


def campground_id(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return value
    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?recreation\.gov/camping/campgrounds/([0-9]+)/?(?:[?#].*)?",
        value, re.IGNORECASE,
    )
    return match[1] if match else None


def search_campgrounds(query: str, limit: int = 15) -> list[dict]:
    query = query.strip()
    if not query or limit <= 0:
        return []
    direct_id = campground_id(query)
    params = urlencode({
        "q": direct_id or query,
        "entity_type": "campground",
        "fq": f"entity_id:{direct_id}" if direct_id else "entity_type:campground",
        "size": limit,
    })
    request = Request(
        f"{RECREATION_URL}/api/search?{params}",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    try:
        rows = fetch_json(request, 8)["results"]
        if not isinstance(rows, list):
            raise ValueError("Unexpected campground results")
    except (OSError, ValueError, KeyError, TypeError):
        if not direct_id:
            raise
        rows = []

    results = []
    for row in rows:
        if row.get("entity_type") != "campground":
            continue
        park_id = campground_id(row.get("entity_id"))
        if not park_id or (direct_id and park_id != direct_id):
            continue
        results.append({
            "id": park_id,
            "name": row["name"],
            "parent_name": row.get("parent_name") or "",
            "city": row.get("city") or "",
            "state": row.get("state_code") or "",
            "url": f"{RECREATION_URL}/camping/campgrounds/{park_id}",
        })
    if direct_id and not results:
        results.append({
            "id": direct_id,
            "name": f"Campground #{direct_id}",
            "parent_name": "",
            "city": "",
            "state": "",
            "url": f"{RECREATION_URL}/camping/campgrounds/{direct_id}",
        })
    return results[:limit]


def availability_window(start_date, end_date, *, inclusive=False):
    today = datetime.now(timezone.utc).date()
    start = date.fromisoformat(start_date) if start_date else today
    end = date.fromisoformat(end_date) if end_date else start + timedelta(days=28)
    if inclusive and end < start:
        raise ValueError("End date must be on or after start date.")
    if not inclusive and end <= start:
        raise ValueError("Check-out must be after check-in.")
    months = (end if inclusive else end - timedelta(days=1)).replace(day=1)
    if (months.year - start.year) * 12 + months.month - start.month >= 7:
        raise ValueError("Choose dates within at most seven calendar months.")
    return start, end


def fetch_availability_month(park_id, month):
    entry = recgov.load_month("campground", park_id, month)
    if entry and "data" in entry:
        return entry["data"]["campsites"]
    query = urlencode({"start_date": f"{month.isoformat()}T00:00:00.000Z"})
    request = Request(
        f"{RECREATION_URL}/api/camps/availability/campground/{park_id}/month?{query}",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    campsites = fetch_json(request, 4)["campsites"]
    recgov.save(recgov.month_key("campground", park_id, month), data={"campsites": recgov.trim_campsites(campsites)})
    return campsites


def availability_stretches(dates):
    stretches = []
    for night in dates:
        end = (date.fromisoformat(night) + timedelta(days=1)).isoformat()
        if stretches and stretches[-1]["end"] == night:
            stretches[-1]["end"] = end
            stretches[-1]["nights"] += 1
        else:
            stretches.append({"start": night, "end": end, "nights": 1})
    return stretches


def fetch_campground_availability(park_id, start_date, end_date, *, weekends_only=False, include_all_sites=False,
                                  fetch_month=fetch_availability_month):
    park_id = campground_id(park_id)
    if not park_id:
        raise ValueError("Use a numeric park ID or Recreation.gov campground URL.")
    start, end = availability_window(start_date, end_date)
    months = []
    month = start.replace(day=1)
    while month < end:
        months.append(month)
        month = (month + timedelta(days=32)).replace(day=1)
    this_month = recgov.today().replace(day=1)
    months = [month for month in months if month >= this_month]
    counts = {}
    for offset in range((end - start).days):
        night = start + timedelta(days=offset)
        if not weekends_only or night.weekday() in (4, 5):
            counts[night.isoformat()] = 0

    sites = {}
    with ThreadPoolExecutor(max_workers=max(1, len(months))) as pool:
        for rows in pool.map(fetch_month, [park_id] * len(months), months):
            for site_id, row in rows.items():
                if not re.fullmatch(r"[0-9]+", site_id):
                    continue
                dates = {night[:10] for night, status in row["availabilities"].items()
                         if status == "Available" and night[:10] in counts}
                if not dates:
                    continue
                site = sites.setdefault(site_id, {
                    "site_id": site_id, "site": row.get("site") or site_id,
                    "loop": row.get("loop") or "", "campsite_type": row.get("campsite_type") or "",
                    "max_num_people": row.get("max_num_people"),
                    "available_dates": set(),
                    "booking_url": f"{RECREATION_URL}/camping/campsites/{site_id}",
                })
                site["available_dates"].update(dates)
    for site in sites.values():
        dates = sorted(site["available_dates"])
        for night in dates:
            counts[night] += 1
        site.update(available_dates=dates, stretches=availability_stretches(dates))
    ordered = sorted(sites.values(), key=lambda site: (-len(site["available_dates"]), site["site_id"]))
    return {
        "park_id": park_id, "start_date": start.isoformat(), "end_date": end.isoformat(),
        "days": [{"date": night, "open_count": count} for night, count in counts.items()],
        "sites": ordered if include_all_sites else ordered[:40], "total_open_sites": len(ordered),
        "park_url": f"{RECREATION_URL}/camping/campgrounds/{park_id}",
    }


def permit_calendar_options(permit_id, division_id, group_size):
    permit_id = parse_permit_input(permit_id)
    if not permit_id:
        raise ValueError("Use a numeric permit ID or Recreation.gov permit URL.")
    if division_id not in (None, "") and not re.fullmatch(r"[0-9]+", str(division_id)):
        raise ValueError("Use a numeric division ID.")
    if isinstance(group_size, str) and re.fullmatch(r"[0-9]+", group_size):
        group_size = int(group_size)
    if type(group_size) is not int or group_size < 1:
        raise ValueError("Group size must be a positive whole number.")
    return permit_id, str(division_id) if division_id not in (None, "") else None, group_size


def fetch_permit_availability_calendar(permit_id, start_date, end_date, *, division_id=None,
                                       group_size=1, weekends_only=False, fetch_permit_avail=None):
    permit_id, division_id, group_size = permit_calendar_options(permit_id, division_id, group_size)
    start, end = availability_window(start_date, end_date, inclusive=True)
    if fetch_permit_avail is None:
        RecreationClient.clear_cache()
        fetch_permit_avail = RecreationClient.get_permit_availability
    availability = fetch_permit_avail(permit_id, datetime.combine(start, datetime.min.time()),
                                     datetime.combine(end, datetime.min.time()))
    divisions = [(key, quotas) for key, quotas in sorted(availability.items())
                 if division_id is None or key == division_id]
    days = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if weekends_only and day.weekday() not in (4, 5):
            continue
        day_key = day.isoformat()
        open_divisions = [{"division_id": key, "remaining": remaining} for key, quotas in divisions
                          if (remaining := quotas.get(day_key, 0)) >= group_size]
        days.append({"date": day_key, "open_count": len(open_divisions), "divisions": open_divisions})
    return {
        "permit_id": permit_id, "division_id": division_id,
        "start_date": start.isoformat(), "end_date": end.isoformat(), "days": days,
        "total_open_days": sum(day["open_count"] > 0 for day in days),
        "permit_url": f"{RECREATION_URL}/permits/{permit_id}",
    }


def change_favorites(favorites, data, *, other_favorites=0):
    change = data.get("action")
    if change == "remove":
        park_id = campground_id(data.get("park_id"))
        if not park_id:
            raise ValueError("Enter a valid campground ID.")
        return [park for park in favorites if park["id"] != park_id]
    if change == "add":
        parks = [data.get("park")]
    elif change == "add_many":
        parks = data.get("parks")
        if not isinstance(parks, list):
            raise ValueError("Select campgrounds to favorite.")
    else:
        raise ValueError("Choose add, add_many, or remove.")
    updated = favorites.copy()
    saved_ids = {park["id"] for park in favorites}
    for park in parks:
        if not isinstance(park, dict):
            raise ValueError("Select a campground to favorite.")
        park_id = campground_id(park.get("id"))
        name = park.get("name")
        if not park_id or not isinstance(name, str) or not name.strip():
            raise ValueError("Select a campground with a name and valid ID.")
        if park_id in saved_ids:
            continue
        check_favorite_limit(len(updated) + other_favorites)
        details = {key: park[key].strip()[:160] for key in ("parent_name", "city", "state")
                   if isinstance(park.get(key), str) and park[key].strip()}
        updated.append({"id": park_id, "name": name.strip()[:160], **details})
        saved_ids.add(park_id)
    return updated


def change_favorite_alerts(alerts, data):
    enabled = data.get("enabled")
    weeks = data.get("weeks", alerts["weeks"])
    if not isinstance(enabled, bool):
        raise ValueError("Choose whether to enable favorite weekend alerts.")
    if type(weeks) is not int or not 1 <= weeks <= 24:
        raise ValueError("Choose between 1 and 24 weeks for favorite weekend alerts.")
    updated = {**alerts, "enabled": enabled, "weeks": weeks}
    if enabled != alerts["enabled"] or weeks != alerts["weeks"]:
        updated.pop("last_availability_state", None)
    return updated


def check_favorite_limit(count):
    if count >= access_control.MAX_FAVORITES_PER_USER:
        raise ValueError(f"You can save up to {access_control.MAX_FAVORITES_PER_USER} favorites across campgrounds and permits.")


def change_favorite_permits(favorites, data, *, other_favorites=0):
    change = data.get("action")
    if change == "remove":
        key = data.get("id")
        if key is None:
            permit_id, division_id, _ = permit_calendar_options(data.get("permit_id"), data.get("division_id"), 1)
            key = f"{permit_id}:{division_id}" if division_id else permit_id
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]+(?::[0-9]+)?", key):
            raise ValueError("Enter a valid favorite permit ID.")
        return [permit for permit in favorites if permit["id"] != key]
    if change == "add":
        permits = [data.get("permit")]
    elif change == "add_many":
        permits = data.get("permits")
        if not isinstance(permits, list):
            raise ValueError("Select permits to favorite.")
    else:
        raise ValueError("Choose add, add_many, or remove.")
    updated = favorites.copy()
    saved_ids = {permit["id"] for permit in favorites}
    for permit in permits:
        if not isinstance(permit, dict):
            raise ValueError("Select a permit to favorite.")
        permit_id, division_id, _ = permit_calendar_options(permit.get("permit_id"), permit.get("division_id"), 1)
        name = permit.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Select a permit with a name.")
        key = f"{permit_id}:{division_id}" if division_id else permit_id
        if key in saved_ids:
            continue
        check_favorite_limit(len(updated) + other_favorites)
        details = {field: permit[field].strip()[:160]
                   for field in ("division_name", "permit_name", "trailhead", "region")
                   if isinstance(permit.get(field), str) and permit[field].strip()}
        updated.append({"id": key, "permit_id": permit_id, "division_id": division_id,
                        "name": name.strip()[:160], **details})
        saved_ids.add(key)
    return updated


def change_favorite_permit_alerts(alerts, data):
    updated = change_favorite_alerts(alerts, data)
    group_size = data.get("group_size", alerts.get("group_size", PERMIT_ALERT_DEFAULTS["group_size"]))
    if type(group_size) is not int or group_size < 1:
        raise ValueError("Group size must be a positive whole number.")
    updated["group_size"] = group_size
    if any(updated.get(key) != alerts.get(key) for key in PERMIT_ALERT_DEFAULTS):
        updated.pop("last_availability_state", None)
        updated.pop("last_availability_states", None)
    return updated


def permit_reminder_state(config, today):
    options = {}
    for favorite in config.get("favorite_permits", []):
        permit_id = reminder_permit_id(favorite["permit_id"])
        options[permit_id] = favorite.get("permit_name") or DISPLAY_NAMES.get(permit_id) or favorite["name"]
    for permit_id, name in DISPLAY_NAMES.items():
        options.setdefault(reminder_permit_id(permit_id), name)
    return {
        "enabled": config.get("permit_release_reminders", False),
        "weekend_drops": config.get(WEEKEND_DROPS, True),
        "targets": sorted(upcoming_targets(config, today), key=lambda target: target["entry_date"]),
        "permits": [{"permit_id": permit_id, "name": name} for permit_id, name in options.items()],
        "min_entry_date": (today + timedelta(days=1)).isoformat(),
    }


def change_permit_reminders(config, data, now):
    today = now.date()
    action = data.get("action")
    state = permit_reminder_state(config, today)
    targets = state["targets"]
    updated = {**config, TARGET_REMINDERS: targets}
    if action == "settings":
        for field, key in (("enabled", "permit_release_reminders"), ("weekend_drops", WEEKEND_DROPS)):
            if field in data:
                if not isinstance(data[field], bool):
                    raise ValueError("Reminder switches must be on or off.")
                updated[key] = data[field]
        if data.get("weekend_drops") is True:
            updated["permit_release_reminders"] = True
        return updated
    if action not in ("add", "remove"):
        raise ValueError("Choose settings, add, or remove.")

    permit_id = reminder_permit_id(data.get("permit_id"))
    entry_date = data.get("entry_date")
    try:
        entry = date.fromisoformat(entry_date)
        if entry.isoformat() != entry_date:
            raise ValueError()
    except (TypeError, ValueError) as error:
        raise ValueError("Enter a valid entry date.") from error
    existing = [target for target in targets
                if target["permit_id"] == permit_id and target["entry_date"] == entry_date]
    if action == "remove":
        updated[TARGET_REMINDERS] = [target for target in targets if target not in existing]
        return updated

    names = {permit["permit_id"]: permit["name"] for permit in state["permits"]}
    if permit_id not in names:
        raise ValueError("Select a favorite or Sierra permit.")
    if entry <= today:
        raise ValueError("Choose a future entry date.")
    if not has_upcoming_release(permit_id, entry, now):
        raise ValueError("No upcoming release window for this permit and entry date. Choose another date.")
    if not existing:
        targets.append({"permit_id": permit_id, "permit_name": names[permit_id], "entry_date": entry_date})
    return updated


def check_searches(searches, name, fetch_available):
    jobs = []
    for search in searches:
        if name is not None:
            if search["name"].lower() != name.lower():
                continue
        elif not search.get("enabled", True):
            continue
        permit = search.get("search_type") == "permit"
        if permit and name is None:
            continue
        for park_id in [None] if permit else search.get("parks", []):
            jobs.append((search, park_id))

    def check_one(job):
        search, park_id = job
        result = {
            "name": search["name"], "search_type": search.get("search_type", "campground"),
            "park_id": park_id, "start_date": search["start_date"], "end_date": search["end_date"],
            "total_open_sites": 0, "days": [], "sites": [],
        }
        if result["search_type"] == "permit":
            return {**result, "error": "Live permit results aren’t available here. Check Telegram for permit alerts."}
        try:
            start = max(date.fromisoformat(search["start_date"]), datetime.now(timezone.utc).date())
            end = date.fromisoformat(search["end_date"])
            if end <= start:
                return {**result, "error": "These search dates have passed."}
            third_month = (start.replace(day=1) + timedelta(days=62)).replace(day=1)
            limit = (third_month + timedelta(days=32)).replace(day=1)
            availability = fetch_available(
                park_id, start.isoformat(), min(end, limit).isoformat(),
                weekends_only=search.get("weekends_only", False),
            )
            return {**result, **availability, "truncated": end > limit}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {**result, "error": AVAILABILITY_ERROR}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(check_one, jobs))


def mini_app_route(event):
    http = (event.get("requestContext") or {}).get("http") or {}
    method = event.get("httpMethod") or http.get("method")
    path = event.get("rawPath") or event.get("path") or ""
    query = event.get("queryStringParameters") or {}
    path_action = re.search(r"/api/([^/]+)/?$", path)
    action = path_action[1] if path_action else None
    if "api" in query or (action is None and "/api/" in path):
        action = query.get("api") or ""
    elif "action" in query:
        action = query["action"] or ""
    return method, action, query


def json_response(status, payload):
    return {
        "statusCode": status,
        "headers": {**CORS_HEADERS, "Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(payload),
    }


def parse_body(event):
    try:
        raw = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw, validate=True)
        data = json.loads(raw)
    except (ValueError, TypeError) as error:
        raise ValueError("Send a valid JSON object.") from error
    if not isinstance(data, dict):
        raise ValueError("Send a valid JSON object.")
    return data


def search_name(data):
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Enter a search name.")
    return name


def new_search(data, name, *, existing_start_date=None):
    is_permit = data.get("search_type") == "permit"
    dates = [data.get(key) for key in ("start_date", "end_date")]
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
           for value in dates):
        raise ValueError("Enter check-in and check-out dates in YYYY-MM-DD format.")
    try:
        start, end = map(date.fromisoformat, dates)
    except ValueError as error:
        raise ValueError("Enter valid check-in and check-out dates.") from error
    today = datetime.now(timezone.utc).date()
    if start < today - timedelta(days=1) and (dates[0] != existing_start_date or end < today):
        raise ValueError("Check-in cannot be in the past.")
    days = (end - start).days
    if is_permit and days < 0:
        raise ValueError("End date must be on or after start date.")
    if is_permit and end < today:
        raise ValueError("End date cannot be in the past.")
    if not is_permit and days <= 0:
        raise ValueError("Check-out must be after check-in.")

    common = {
        "name": name,
        "enabled": True,
        "start_date": dates[0],
        "end_date": dates[1],
        "created_at": datetime.now().isoformat(),
        "last_availability_state": None,
    }
    if is_permit:
        permit_id = parse_permit_input(data.get("permit_id"))
        if not permit_id:
            raise ValueError("Use a numeric permit ID or Recreation.gov permit URL.")
        division_ids = data.get("division_ids", [])
        if not isinstance(division_ids, list) or any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value) for value in division_ids
        ):
            raise ValueError("Use a list of numeric division IDs.")
        group_size = data.get("group_size", 1)
        if type(group_size) is not int or group_size < 1:
            raise ValueError("Group size must be a positive whole number.")
        weekends_only = data.get("weekends_only", False)
        if type(weekends_only) is not bool:
            raise ValueError("Weekends only must be true or false.")
        if weekends_only and not any((start.weekday() + offset) % 7 in (4, 5)
                                     for offset in range(min(days + 1, 7))):
            raise ValueError("Weekends-only permit searches must include at least one Friday or Saturday.")
        return {
            **common,
            "search_type": "permit",
            "permits": [permit_id],
            "division_ids": division_ids,
            "group_size": group_size,
            **({"weekends_only": weekends_only} if "weekends_only" in data else {}),
        }

    parks = data.get("parks", [data.get("park_id")])
    if not isinstance(parks, list) or not parks:
        raise ValueError("Select a campground or enter a park ID.")
    park_ids = [campground_id(park) for park in parks]
    if not all(park_ids):
        raise ValueError("Use numeric park IDs or Recreation.gov campground URLs.")
    weekends_only = data.get("weekends_only", False)
    if type(weekends_only) is not bool:
        raise ValueError("Weekends only must be true or false.")
    allow_mixed_sites = data.get("allow_mixed_sites", False)
    if type(allow_mixed_sites) is not bool:
        raise ValueError("Allow splitting across sites must be true or false.")
    nights = data.get("nights")
    if weekends_only and (nights is None or nights == ""):
        nights = min(2, days)
    elif "nights" not in data:
        nights = days
    if weekends_only and type(nights) is int and nights > 2:
        raise ValueError("Weekends-only searches support at most 2 consecutive nights.")
    if type(nights) is not int or not 1 <= nights <= days:
        raise ValueError(f"Consecutive nights must be between 1 and {days}.")
    return {
        **common,
        "parks": list(dict.fromkeys(park_ids)),
        "campsite_type": None,
        "campsite_ids": [],
        "nights": nights,
        "weekends_only": weekends_only,
        "allow_mixed_sites": allow_mixed_sites,
        "priority": "normal",
    }


def updated_search(existing, data, name):
    editable = {**existing, **data, "search_type": existing.get("search_type")}
    if editable["search_type"] == "permit":
        permits = existing.get("permits") or existing.get("parks") or []
        editable.setdefault("permit_id", permits[0] if permits else None)
    else:
        if "park_id" in data and "parks" not in data:
            editable.pop("parks", None)
        if "nights" in data and data["nights"] in (None, ""):
            editable.pop("nights")
    validated = new_search(editable, name, existing_start_date=existing.get("start_date"))
    for field in ("enabled", "created_at", "priority", "campsite_type", "campsite_ids"):
        if field in existing:
            validated[field] = existing[field]
    return {**existing, **validated}


def user_settings(config):
    persisted = config.get("settings", {})
    return {key: {**default, **persisted.get(key, {})} if isinstance(default, dict)
            else persisted.get(key, default) for key, default in SETTINGS_DEFAULTS.items()}


def change_settings(settings, data):
    if data.keys() - SETTINGS_DEFAULTS.keys():
        raise ValueError("Unknown setting.")
    updated = {**settings}
    for key in ("quiet_hours", "notifications"):
        if key in data:
            fields = data[key]
            if not isinstance(fields, dict) or fields.keys() - SETTINGS_DEFAULTS[key].keys():
                raise ValueError("Invalid " + key.replace("_", " ") + " settings.")
            updated[key] = {**settings[key], **fields}
    for key in ("theme", "default_group_size"):
        if key in data:
            updated[key] = data[key]
    if updated["theme"] not in ("system", "light", "dark"):
        raise ValueError("Choose System, Light, or Dark.")
    size = updated["default_group_size"]
    if type(size) is not int or not 1 <= size <= 99:
        raise ValueError("Default group size must be between 1 and 99.")
    quiet = updated["quiet_hours"]
    if type(quiet["enabled"]) is not bool or any(
        type(quiet[key]) is not int or not 0 <= quiet[key] <= 23 for key in ("start_hour", "end_hour")
    ):
        raise ValueError("Quiet hours must use whole hours from 0 to 23.")
    if any(type(value) is not bool for value in updated["notifications"].values()):
        raise ValueError("Notification preferences must be on or off.")
    return updated


def admin_summary(state, configs, current_user):
    admin_ids = access_control.parse_admin_ids()
    configs_by_id = {str(config["user_id"]): config for config in configs}
    profiles = {key: record for key, record in state["users"].items() if key not in admin_ids}
    profiles.update({
        key: current_user if key == str(current_user["id"]) else {"id": int(key)}
        for key in admin_ids
    })
    users = []
    for key, profile in profiles.items():
        searches = configs_by_id.get(key, {}).get("searches", [])
        users.append({
            "id": profile["id"], "name": access_control.display_name(profile), "username": profile.get("username"),
            "is_admin": key in admin_ids, "invited_by": profile.get("invited_by"),
            "invited_by_name": profile.get("invited_by_name"), "joined_at": profile.get("joined_at"),
            "active_searches": sum(bool(search.get("enabled", True)) for search in searches),
            "total_searches": len(searches),
        })
    return {
        "users": sorted(users, key=lambda user: (not user["is_admin"], user["name"].casefold(), user["id"])),
        "user_count": len(users), "active_searches": sum(user["active_searches"] for user in users),
        "total_searches": sum(user["total_searches"] for user in users),
        "invites_enabled": state.get("invites_enabled", True),
        "pending_invites": sum(invite["used_by"] is None for invite in state["invites"].values()),
    }


def handle_access_request(action, event, user, bot_token, bucket_name, load_state_fn, save_state_fn,
                          get_all_configs_fn, get_bot_username_fn, load_config_fn, save_config_fn):
    try:
        if action == "invite":
            username = get_bot_username_fn(bot_token)
            invite = access_control.create_invite(
                bucket_name, user, load_state_fn=load_state_fn, save_state_fn=save_state_fn,
            )
            link, text = access_control.build_onboarding_text(username, invite["code"])
            return json_response(201, {
                "code": invite["code"], "deep_link": link, "onboarding_text": text, "created_at": invite["created_at"],
            })
        if action == "admin_revoke":
            target = parse_body(event).get("user_id")
            if type(target) is not int or target <= 0:
                raise ValueError("Choose a valid Telegram user ID.")
            if load_config_fn is None or save_config_fn is None:
                from telegram_handler import load_user_config, save_user_config
                load_config_fn = load_config_fn or load_user_config
                save_config_fn = save_config_fn or save_user_config
            access_control.revoke_user(
                bucket_name, target, load_state_fn=load_state_fn, save_state_fn=save_state_fn,
                load_config_fn=load_config_fn, save_config_fn=save_config_fn,
            )
        if action == "admin_invites":
            enabled = parse_body(event).get("enabled")
            if type(enabled) is not bool:
                raise ValueError("Choose whether invites should be enabled.")
            access_control.set_invites_enabled(
                bucket_name, enabled, load_state_fn=load_state_fn, save_state_fn=save_state_fn,
            )
        if get_all_configs_fn is None:
            from telegram_handler import get_all_user_configs
            get_all_configs_fn = get_all_user_configs
        return json_response(200, admin_summary(load_state_fn(bucket_name), get_all_configs_fn(bucket_name), user))
    except access_control.InviteError as error:
        return json_response(403, {"error": str(error)})
    except ValueError as error:
        return json_response(400, {"error": str(error)})
    except access_control.AccessConflict as error:
        return json_response(409, {"error": str(error)})
    except Exception as error:
        recgov.LOG.warning("Could not manage Telegram access: %s", type(error).__name__)
        return json_response(502, {"error": "Couldn't manage Telegram access. Try again shortly."})


def handle_mini_app_request(event, bot_token, bucket_name, load_config_fn=None,
                            save_config_fn=None, manual_check_fn=None, *,
                            fetch_available=fetch_campground_availability, find_campgrounds=search_campgrounds,
                            find_permits=search_permits, find_permit_divisions=fetch_permit_divisions,
                            fetch_permit_available=fetch_permit_availability_calendar,
                            load_notifications_fn=load_notifications, get_api_health_fn=recgov.get_api_health,
                            load_access_state_fn=None, save_access_state_fn=None, get_all_configs_fn=None,
                            get_bot_username_fn=None):
    method, action, query = mini_app_route(event)
    if method == "OPTIONS":
        return {"statusCode": 204, "headers": CORS_HEADERS, "body": ""}
    if method == "GET" and action is None:
        return {
            "statusCode": 200,
            "headers": {**CORS_HEADERS, "Content-Type": "text/html; charset=utf-8"},
            "body": pkgutil.get_data(__name__, "mini_app.html").decode("utf-8"),
        }

    allowed_methods = {
        "campgrounds": ("GET",),
        "permits": ("GET",),
        "permit_divisions": ("GET",),
        "availability": ("GET",),
        "permit_availability": ("GET",),
        "favorites": ("POST",),
        "favorite_alerts": ("POST",),
        "favorite_permits": ("POST",),
        "favorite_permit_alerts": ("POST",),
        "permit_reminders": ("GET", "POST"),
        "searches": ("GET", "POST"),
        "update": ("POST",),
        "toggle": ("POST",),
        "toggle_mixed_sites": ("POST",),
        "delete": ("POST",),
        "check": ("POST",),
        "activity": ("GET",),
        "settings": ("POST",),
        "invite": ("POST",),
        "admin": ("GET",),
        "admin_revoke": ("POST",),
        "admin_invites": ("POST",),
    }
    if action not in allowed_methods:
        return json_response(404, {"error": "Unknown search manager endpoint."})
    if method not in allowed_methods[action]:
        response = json_response(405, {"error": "Method not allowed."})
        response["headers"]["Allow"] = ", ".join(allowed_methods[action])
        return response
    headers = {key.lower(): value for key, value in (event.get("headers") or {}).items()}
    try:
        user = validate_telegram_init_data(headers.get("x-telegram-init-data", ""), bot_token)
    except ValueError as error:
        return json_response(401, {"error": str(error)})
    user_id = user["id"]
    admin = access_control.is_admin(user_id)
    access_state = None

    def load_for_auth(bucket):
        nonlocal access_state
        access_state = (load_access_state_fn or access_control.load_access_state)(bucket)
        return access_state

    if not access_control.is_user_allowed(bucket_name, user_id, load_state_fn=load_for_auth):
        return json_response(403, {"error": "Unauthorized Telegram user"})
    if action in ("invite", "admin", "admin_revoke", "admin_invites"):
        if action != "invite" and not admin:
            return json_response(403, {"error": "Admin access required."})
        return handle_access_request(
            action, event, user, bot_token, bucket_name, load_access_state_fn or access_control.load_access_state,
            save_access_state_fn or access_control.save_access_state, get_all_configs_fn,
            get_bot_username_fn or access_control.get_bot_username, load_config_fn, save_config_fn,
        )

    if action == "activity":
        try:
            return json_response(200, {
                "notifications": load_notifications_fn(bucket_name, user_id), "api_health": get_api_health_fn(),
            })
        except Exception as error:
            recgov.LOG.warning("Could not load Mini App activity: %s", type(error).__name__)
            return json_response(502, {"error": "Couldn't load recent activity. Try again shortly."})

    if action == "campgrounds":
        try:
            return json_response(200, {"results": find_campgrounds(query.get("q") or "")})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return json_response(502, {"error": "Couldn't reach Recreation.gov. Try again shortly.",
                                       "api_health": get_api_health_fn()})

    if action in ("permits", "permit_divisions"):
        if action == "permit_divisions":
            permit_id = parse_permit_input(query.get("permit_id"))
            if not permit_id:
                return json_response(400, {"error": "Use a numeric permit ID or Recreation.gov permit URL."})
        try:
            if action == "permits":
                return json_response(200, {"results": find_permits(query.get("q") or "", region=query.get("region") or "")})
            return json_response(200, find_permit_divisions(permit_id))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return json_response(502, {"error": "Couldn't load permit details from Recreation.gov. Try again shortly.",
                                       "api_health": get_api_health_fn()})

    if action == "availability":
        park_id = campground_id(query.get("park_id"))
        if not park_id:
            return json_response(400, {"error": "Enter a valid campground ID."})
        try:
            start, end = availability_window(query.get("start_date"), query.get("end_date"))
        except (ValueError, TypeError, OverflowError) as error:
            return json_response(400, {"error": str(error)})
        try:
            recgov.set_max_age(recgov.BROWSE_TTL)
            options = {"weekends_only": query.get("weekends_only") == "true"}
            if query.get("include_all_sites") == "true":
                options["include_all_sites"] = True
            result = fetch_available(park_id, start.isoformat(), end.isoformat(), **options)
            return json_response(200, result)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return json_response(502, {"error": AVAILABILITY_ERROR, "api_health": get_api_health_fn()})

    if action == "permit_availability":
        try:
            permit_id, division_id, group_size = permit_calendar_options(
                query.get("permit_id"), query.get("division_id"), query.get("group_size", 1)
            )
            start, end = availability_window(query.get("start_date"), query.get("end_date"), inclusive=True)
        except (ValueError, TypeError, OverflowError) as error:
            return json_response(400, {"error": str(error)})
        try:
            recgov.set_max_age(recgov.BROWSE_TTL)
            result = fetch_permit_available(permit_id, start.isoformat(), end.isoformat(), division_id=division_id,
                                            group_size=group_size, weekends_only=query.get("weekends_only") == "true")
            return json_response(200, result)
        except (OSError, RecreationRequestError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return json_response(502, {"error": AVAILABILITY_ERROR, "api_health": get_api_health_fn()})

    if method == "POST":
        try:
            data = {} if action == "check" and event.get("body") in (None, "", "null") else parse_body(event)
            if action == "update":
                name = search_name({"name": data.get("original_name", data.get("name"))})
            elif action in ("searches", "toggle", "toggle_mixed_sites", "delete") or (
                action == "check" and "name" in data
            ):
                name = search_name(data)
            else:
                name = None
            if action == "searches":
                name = name.strip()
                added = new_search(data, name)
        except ValueError as error:
            return json_response(400, {"error": str(error)})

    if load_config_fn is None or (method == "POST" and action != "check" and save_config_fn is None):
        from telegram_handler import load_user_config, save_user_config
        load_config_fn = load_config_fn or load_user_config
        save_config_fn = save_config_fn or save_user_config

    config = load_config_fn(bucket_name, user_id)
    if action == "check":
        # A full check reads back what campbot just fetched instead of querying again.
        recgov.set_max_age(recgov.MANUAL_TTL)
        if name is None and manual_check_fn is not None:
            manual_check_fn(user_id, bot_token, bucket_name, user_id)
        return json_response(200, {
            "ok": True, "results": check_searches((config or {}).get("searches", []), name, fetch_available),
        })
    if config is None:
        return json_response(500, {"error": "Couldn't load your searches."})
    if action == "permit_reminders":
        now = recgov.now()
        if method == "POST":
            try:
                updated = change_permit_reminders(config, data, now)
            except ValueError as error:
                return json_response(400, {"error": str(error)})
            if updated != config and not save_config_fn(bucket_name, user_id, updated):
                return json_response(500, {"error": "Couldn't save your permit reminders."})
            config = updated
        return json_response(200, permit_reminder_state(config, now.date()))

    searches = config.get("searches", [])
    alerts = {**CAMP_ALERT_DEFAULTS, **config.get("favorite_weekend_alerts", {})}
    permit_alerts = {**PERMIT_ALERT_DEFAULTS, **config.get("favorite_permit_weekend_alerts", {})}
    favorites = config.get("favorites", [])
    favorite_permits = config.get("favorite_permits", [])
    if method == "GET":
        return json_response(200, {
            "searches": searches, "archived_searches": config.get("archived_searches", []), "user": user,
            "favorites": favorites, "favorite_weekend_alerts": alerts,
            "favorite_permits": favorite_permits, "favorite_permit_weekend_alerts": permit_alerts,
            "settings": user_settings(config), "api_health": get_api_health_fn(),
            "is_admin": admin,
            "limits": {"max_searches": access_control.MAX_SEARCHES_PER_USER,
                       "max_favorites": access_control.MAX_FAVORITES_PER_USER},
            **({"invites_enabled": access_state.get("invites_enabled", True)} if access_state is not None else {}),
        })

    if action == "settings":
        try:
            settings = change_settings(user_settings(config), data)
        except ValueError as error:
            return json_response(400, {"error": str(error)})
        if not save_config_fn(bucket_name, user_id, {**config, "settings": settings}):
            return json_response(500, {"error": "Couldn't save your settings."})
        return json_response(200, {"settings": settings})

    if action == "favorite_permit_alerts":
        try:
            permit_alerts = change_favorite_permit_alerts(permit_alerts, data)
        except ValueError as error:
            return json_response(400, {"error": str(error)})
        if not save_config_fn(bucket_name, user_id, {**config, "favorite_permit_weekend_alerts": permit_alerts}):
            return json_response(500, {"error": "Couldn't save your favorite permit weekend alerts."})
        return json_response(200, {"favorite_permit_weekend_alerts": permit_alerts})

    if action == "favorite_permits":
        try:
            updated = change_favorite_permits(favorite_permits, data, other_favorites=len(favorites))
        except ValueError as error:
            return json_response(400, {"error": str(error)})
        states = permit_alerts.get("last_availability_states")
        if states and updated != favorite_permits:
            states = states.copy()
            if data["action"] == "remove":
                removed = next(permit for permit in favorite_permits if permit not in updated)
                permit_id = removed["permit_id"]
                division_id = removed.get("division_id")
                if not division_id or not any(permit["permit_id"] == permit_id for permit in updated):
                    states.pop(permit_id, None)
                elif permit_id in states and "favorite_permit_dates" in states[permit_id]:
                    state = states[permit_id]
                    states[permit_id] = {**state, "favorite_permit_dates": [
                        entry for entry in state["favorite_permit_dates"] if entry.partition(":")[0] != division_id
                    ]}
            else:
                for permit in updated:
                    if permit not in favorite_permits:
                        states.pop(permit["permit_id"], None)
            permit_alerts["last_availability_states"] = states
            config = {**config, "favorite_permit_weekend_alerts": permit_alerts}
        if not save_config_fn(bucket_name, user_id, {**config, "favorite_permits": updated}):
            return json_response(500, {"error": "Couldn't save your favorite permits."})
        return json_response(200, {"favorite_permits": updated})

    if action == "favorite_alerts":
        try:
            alerts = change_favorite_alerts(alerts, data)
        except ValueError as error:
            return json_response(400, {"error": str(error)})
        if not save_config_fn(bucket_name, user_id, {**config, "favorite_weekend_alerts": alerts}):
            return json_response(500, {"error": "Couldn't save your favorite weekend alerts."})
        return json_response(200, {"favorite_weekend_alerts": alerts})

    if action == "favorites":
        try:
            favorites = change_favorites(favorites, data, other_favorites=len(favorite_permits))
        except ValueError as error:
            return json_response(400, {"error": str(error)})
        if not save_config_fn(bucket_name, user_id, {**config, "favorites": favorites}):
            return json_response(500, {"error": "Couldn't save your favorites."})
        return json_response(200, {"favorites": favorites})

    index = next((i for i, search in enumerate(searches)
                  if search["name"].lower() == name.lower()), None)
    if action == "searches":
        if index is not None:
            return json_response(409, {"error": "You already have a search with that name."})
        if len(searches) >= access_control.MAX_SEARCHES_PER_USER:
            return json_response(400, {"error": (
                f"You can save up to {access_control.MAX_SEARCHES_PER_USER} searches. Delete one to add another."
            )})
        searches = [*searches, added]
    elif index is None:
        return json_response(404, {"error": "Search not found."})
    else:
        searches = searches.copy()
        if action == "update":
            existing = searches[index]
            try:
                new_name = search_name(data).strip() if "name" in data else existing["name"]
            except ValueError as error:
                return json_response(400, {"error": str(error)})
            if any(i != index and search["name"].lower() == new_name.lower()
                   for i, search in enumerate(searches)):
                return json_response(409, {"error": "You already have a search with that name."})
            try:
                updated = updated_search(existing, data, new_name)
            except ValueError as error:
                return json_response(400, {"error": str(error)})
            searches[index] = updated
        elif action == "toggle":
            search = searches[index]
            searches[index] = {**search, "enabled": not search.get("enabled", True)}
        elif action == "toggle_mixed_sites":
            search = searches[index]
            searches[index] = {**search, "allow_mixed_sites": not bool(search.get("allow_mixed_sites", False))}
        else:
            searches.pop(index)

    if not save_config_fn(bucket_name, user_id, {**config, "searches": searches}):
        return json_response(500, {"error": "Couldn't save your changes."})
    if action == "searches":
        return json_response(201, {"search": added, "searches": searches})
    if action == "update":
        return json_response(200, {"search": updated, "searches": searches})
    return json_response(200, {"searches": searches})
