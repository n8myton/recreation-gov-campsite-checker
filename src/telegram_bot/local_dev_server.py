"""Run a localhost preview: python src/telegram_bot/local_dev_server.py --demo."""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from urllib.parse import parse_qsl, urlencode, urlsplit

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "campsite_checker"))

from mini_app import (
    PERMIT_ALERT_DEFAULTS, campground_id, change_favorite_permits, fetch_campground_availability,
    fetch_permit_availability_calendar, handle_mini_app_request, new_search,
)
from sierra_permits import CATALOG, fetch_permit_divisions, search_permits


DEMO_PARKS = [
    {"id": "232447", "name": "Upper Pines", "parent_name": "Yosemite National Park", "state": "CA"},
    {"id": "232471", "name": "Jumbo Rocks", "parent_name": "Joshua Tree National Park", "state": "CA"},
    {"id": "233116", "name": "Kirk Creek", "parent_name": "Big Sur", "state": "CA"},
    {"id": "232472", "name": "Indian Cove", "parent_name": "Joshua Tree National Park", "state": "CA"},
    {"id": "232473", "name": "Black Rock", "parent_name": "Joshua Tree National Park", "state": "CA"},
    {"id": "251973", "name": "Ryan", "parent_name": "Joshua Tree National Park", "state": "CA"},
]


def demo_campgrounds(query):
    park_id = campground_id(query)
    if park_id:
        return [park for park in DEMO_PARKS if park["id"] == park_id] or [
            {"id": park_id, "name": f"Campground #{park_id}"},
        ]
    return [park for park in DEMO_PARKS
            if query.casefold() in f"{park['name']} {park['parent_name']} {park['state']}".casefold()]


def demo_availability_month(park_id, month):
    rows = {}
    next_month = (month + timedelta(days=32)).replace(day=1)
    for index in range(16):
        site_id = str(int(park_id) * 100 + index)
        rows[site_id] = {
            "site": f"{index + 1:02}", "loop": f"Loop {chr(65 + index // 6)}",
            "campsite_type": ("Tent", "Standard", "RV", "Walk-in")[index % 4],
            "max_num_people": 4 if index % 2 else 6,
            "availabilities": {
                night.isoformat(): "Available"
                for offset in range((next_month - month).days)
                if (night := month + timedelta(days=offset)).toordinal() % 13 not in (2, 5)
                and (night.toordinal() + int(park_id)) % 11
                in ((index + 1) % 11, (index + 2) % 11, 2 + index % 3)
            },
        }
    return rows


def demo_availability(*args, **kwargs):
    return fetch_campground_availability(*args, **kwargs, fetch_month=demo_availability_month)


def demo_permit_divisions(permit_id):
    def offline(*_):
        raise OSError("Demo mode is offline.")

    return fetch_permit_divisions(permit_id, fetch_json_fn=offline)


def demo_permits(query, *, region=""):
    return search_permits(query, region=region, fetch_permit_content=demo_permit_divisions)


def demo_permit_availability(*args, **kwargs):
    def quotas(permit_id, start, end):
        division_ids = [division_id for _, _, _, resource, division_id, _, _ in CATALOG if resource == permit_id]
        if kwargs.get("division_id") and kwargs["division_id"] not in division_ids:
            division_ids.append(kwargs["division_id"])
        return {
            division_id: {
                day.date().isoformat(): (day.toordinal() + int(division_id)) % 7
                for offset in range((end - start).days + 1)
                if (day := start + timedelta(days=offset)).toordinal() % 13 not in (2, 5, 8)
            }
            for division_id in division_ids
        }

    return fetch_permit_availability_calendar(*args, **kwargs, fetch_permit_avail=quotas)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--demo", action="store_true", help="Use a local demo Telegram user and sample searches.")
    args = parser.parse_args()

    token = secrets.token_hex(32)
    config = {"searches": [], "archived_searches": []}
    configs = {1: config}
    access_state = {"invites_enabled": True, "users": {}, "invites": {}}
    demo_lock = Lock()
    demo_health = {"state": "throttled", "status": 429, "failures": 1,
                   "retry_until": time.time() + 300, "last_ok_at": time.time() - 180,
                   "last_error_at": time.time()}
    demo_notifications = [
        {"type": "campground", "title": "Upper Pines · Friday + Saturday",
         "timestamp": datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat(),
         "message": "A Friday + Saturday campsite just opened at Upper Pines.",
         "url": "https://www.recreation.gov/camping/campgrounds/232447"},
        {"type": "permit", "title": "Mt. Whitney permit opening",
         "timestamp": datetime.fromtimestamp(time.time() - 86400, timezone.utc).isoformat(),
         "message": "A Mt. Whitney permit opening was found for your search.",
         "url": "https://www.recreation.gov/permits/445860"},
    ]
    if args.demo:
        os.environ["ALLOWED_TELEGRAM_USER_IDS"] = "1"
        config["favorites"] = DEMO_PARKS[:3]
        config["favorite_weekend_alerts"] = {"enabled": False, "weeks": 12}
        config["favorite_permits"] = change_favorite_permits([], {
            "action": "add_many",
            "permits": [demo_permits(row[1])[0] for row in (CATALOG[2], CATALOG[6])],
        })
        config["favorite_permit_weekend_alerts"] = PERMIT_ALERT_DEFAULTS.copy()
        config["settings"] = {"default_group_size": 3}
        today = date.today()
        samples = [
            ("Upper Pines Campground", "232447", 14, 16, True),
            ("Joshua Tree weekend", "232471", 28, 31, False),
        ]
        for name, park, start, end, enabled in samples:
            search = new_search({
                "park_id": park,
                "start_date": (today + timedelta(days=start)).isoformat(),
                "end_date": (today + timedelta(days=end)).isoformat(),
                "nights": 2,
                "weekends_only": not enabled,
                "allow_mixed_sites": enabled,
            }, name)
            count = 3 if enabled else 0
            checked = datetime.now(timezone.utc) - timedelta(minutes=12 if enabled else 36)
            config["searches"].append({**search, "enabled": enabled, "last_availability_state": {
                "has_sites": count > 0, "site_count": count, "last_checked": checked.isoformat(),
            }})
        config["searches"].append(new_search({
            "search_type": "permit",
            "permit_id": "445856",
            "division_ids": ["8562"],
            "group_size": 3,
            "weekends_only": True,
            "start_date": (today + timedelta(days=21)).isoformat(),
            "end_date": (today + timedelta(days=27)).isoformat(),
        }, "Incredible Hulk · Little Slide Canyon"))
        config["searches"][-1]["last_availability_state"] = {
            "has_sites": True, "site_count": 1,
            "last_checked": (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat(),
        }
        config["archived_searches"].append({
            **config["searches"][0],
            "name": "Upper Pines · Previous trip",
            "enabled": False,
            "start_date": (today - timedelta(days=11)).isoformat(),
            "end_date": (today - timedelta(days=9)).isoformat(),
            "created_at": (today - timedelta(days=30)).isoformat(),
            "archived_at": (today - timedelta(days=8)).isoformat(),
        })
        joined = datetime.now(timezone.utc).isoformat()
        for user_id, name, username, inviter, inviter_name, sample in (
            (2, "Riley", "rileytrails", 1, "Camper", config["searches"][0]),
            (3, "Morgan", "morganoutdoors", 2, "Riley", config["searches"][1]),
        ):
            access_state["users"][str(user_id)] = {
                "id": user_id, "first_name": name, "username": username, "invited_by": inviter,
                "invited_by_name": inviter_name, "joined_at": joined,
            }
            configs[user_id] = {"searches": [deepcopy(sample)]}

    def save_config(_bucket, user, updated):
        configs[user] = updated
        return True

    def save_access(_bucket, updated):
        access_state.update(updated)

    class Handler(BaseHTTPRequestHandler):
        def dispatch(self):
            url = urlsplit(self.path)
            headers = dict(self.headers)
            if args.demo:
                fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": 1, "first_name": "Camper"})}
                check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
                secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
                fields["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
                headers["X-Telegram-Init-Data"] = urlencode(fields)
            event = {
                "httpMethod": self.command,
                "path": url.path,
                "queryStringParameters": dict(parse_qsl(url.query, keep_blank_values=True)),
                "headers": headers,
                "body": self.rfile.read(int(self.headers.get("Content-Length", 0))),
            }
            with demo_lock:
                response = handle_mini_app_request(event, token, "local", lambda _, user: configs.get(user),
                                                   save_config, **(
                {"fetch_available": demo_availability, "find_campgrounds": demo_campgrounds,
                 "find_permits": demo_permits, "find_permit_divisions": demo_permit_divisions,
                 "fetch_permit_available": demo_permit_availability,
                 "load_notifications_fn": lambda *_: demo_notifications,
                 "get_api_health_fn": lambda: demo_health,
                 "load_access_state_fn": lambda _: deepcopy(access_state), "save_access_state_fn": save_access,
                 "get_all_configs_fn": lambda _: [{**item, "user_id": user} for user, item in configs.items()],
                 "get_bot_username_fn": lambda _: "CampbotDemoBot"}
                if args.demo else {}
                ))
            self.send_response(response["statusCode"])
            for key, value in response["headers"].items():
                self.send_header(key, value)
            if args.demo:
                self.send_header("X-Mini-App-Demo", "true")
            self.end_headers()
            self.wfile.write(response["body"].encode())

        do_GET = do_POST = do_OPTIONS = dispatch

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Search Manager preview: http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
