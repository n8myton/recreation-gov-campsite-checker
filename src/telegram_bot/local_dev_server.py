"""Run a localhost preview: python src/telegram_bot/local_dev_server.py --demo."""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

from mini_app import handle_mini_app_request, new_search


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--demo", action="store_true", help="Use a local demo Telegram user and sample searches.")
    args = parser.parse_args()

    token = secrets.token_hex(32)
    config = {"searches": [], "archived_searches": []}
    if args.demo:
        os.environ["ALLOWED_TELEGRAM_USER_IDS"] = "1"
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
            config["searches"].append({**search, "enabled": enabled})
        config["searches"].append(new_search({
            "search_type": "permit",
            "permit_id": "233262",
            "division_ids": ["17", "19"],
            "group_size": 3,
            "start_date": (today + timedelta(days=21)).isoformat(),
            "end_date": (today + timedelta(days=25)).isoformat(),
        }, "Yosemite Wilderness"))
        config["archived_searches"].append({
            **config["searches"][0],
            "name": "Upper Pines · Previous trip",
            "enabled": False,
            "start_date": (today - timedelta(days=11)).isoformat(),
            "end_date": (today - timedelta(days=9)).isoformat(),
            "created_at": (today - timedelta(days=30)).isoformat(),
            "archived_at": (today - timedelta(days=8)).isoformat(),
        })

    def save_config(_bucket, _user, updated):
        config.update(updated)
        return True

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
            response = handle_mini_app_request({
                "httpMethod": self.command,
                "path": url.path,
                "queryStringParameters": dict(parse_qsl(url.query, keep_blank_values=True)),
                "headers": headers,
                "body": self.rfile.read(int(self.headers.get("Content-Length", 0))),
            }, token, "local", lambda *_: config, save_config)
            self.send_response(response["statusCode"])
            for key, value in response["headers"].items():
                self.send_header(key, value)
            if args.demo:
                self.send_header("X-Mini-App-Demo", "true")
            self.end_headers()
            self.wfile.write(response["body"].encode())

        do_GET = do_POST = do_OPTIONS = dispatch

    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Search Manager preview: http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
