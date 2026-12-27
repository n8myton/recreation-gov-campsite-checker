import calendar
import logging
import math
import os
from datetime import datetime

import requests
import user_agent 

import recgov
from utils import formatter

LOG = logging.getLogger(__name__)
DEFAULT_TIMEOUT = 10


def _iter_months(start_date, end_date):
    month_date = datetime(start_date.year, start_date.month, 1)
    end_month = datetime(end_date.year, end_date.month, 1)
    while month_date <= end_month:
        yield month_date
        if month_date == end_month:
            break
        year, month_index = divmod(month_date.month, 12)
        month_date = month_date.replace(year=month_date.year + year, month=month_index + 1)


class RecreationRequestError(RuntimeError):
    def __init__(self, status_code, message):
        self.status_code = status_code
        self.message = message
        super().__init__("failedRequest", message)


class RecreationClient:

    BASE_URL = "https://www.recreation.gov"
    AVAILABILITY_ENDPOINT = (
        BASE_URL + "/api/camps/availability/campground/{park_id}/month"
    )
    MAIN_PAGE_ENDPOINT = BASE_URL + "/api/camps/campgrounds/{park_id}"
    PERMIT_CONTENT_ENDPOINT = BASE_URL + "/api/permitcontent/{permit_id}"
    PERMIT_AVAILABILITY_ENDPOINT = BASE_URL + "/api/permits/{permit_id}/availability/month"
    PERMIT_INYO_AVAILABILITY_ENDPOINT = BASE_URL + "/api/permitinyo/{permit_id}/availabilityv2"

    headers = {"User-Agent": user_agent.generate_user_agent() }
    _session = requests.Session()
    _availability_cache = {}
    _park_name_cache = {}
    _permit_cache = {}

    @classmethod
    def clear_cache(cls):
        cls._availability_cache.clear()
        cls._park_name_cache.clear()
        cls._permit_cache.clear()
    
    @classmethod
    def get_availability(cls, park_id, month_date):
        key = (str(park_id), month_date.year, month_date.month)
        if key in cls._availability_cache:
            return cls._availability_cache[key]

        def fetch():
            params = {"start_date": formatter.format_date(month_date)}
            LOG.debug(
                "Querying for {} with these params: {}".format(park_id, params)
            )
            return cls._send_request(cls.AVAILABILITY_ENDPOINT.format(park_id=park_id), params)

        resp = cls._cached_month(
            "campground", park_id, month_date, fetch,
            lambda resp: {"campsites": recgov.trim_campsites(resp["campsites"])},
        )
        cls._availability_cache[key] = resp
        return resp

    @classmethod
    def _cached_month(cls, kind, resource_id, month_date, fetch, compact=lambda data: data):
        entry = recgov.load_month(kind, resource_id, month_date)
        if entry:
            if "status" in entry:
                raise RecreationRequestError(entry["status"], entry["message"])
            return entry["data"]
        key = recgov.month_key(kind, resource_id, month_date)
        try:
            data = fetch()
        except RecreationRequestError as error:
            # Failures wait for the next polling slot too; blocks are handled by backoff.
            if error.status_code not in recgov.BACKOFF:
                recgov.save(key, status=error.status_code, message=error.message)
            raise
        recgov.save(key, data=compact(data))
        return data

    @classmethod
    def get_park_name(cls, park_id):
        key = str(park_id)
        if key not in cls._park_name_cache:
            entry = recgov.load(f"metadata/park-{key}.json", recgov.STATIC_TTL)
            if entry:
                name = entry["name"]
            else:
                resp = cls._send_request(
                    cls.MAIN_PAGE_ENDPOINT.format(park_id=park_id), {}
                )
                name = resp["campground"]["facility_name"]
                recgov.save(f"metadata/park-{key}.json", name=name)
            cls._park_name_cache[key] = name
        return cls._park_name_cache[key]

    @classmethod
    def get_permit_content(cls, permit_id):
        key = f"metadata/permit-{permit_id}.json"
        if key not in cls._permit_cache:
            entry = recgov.load(key, recgov.STATIC_TTL)
            if entry:
                content = entry["content"]
            else:
                payload = cls._send_request(cls.PERMIT_CONTENT_ENDPOINT.format(permit_id=permit_id), {})["payload"]
                content = {
                    "name": payload["name"],
                    "divisions": {
                        division_id: {"name": info["name"]} if "name" in info else {}
                        for division_id, info in payload["divisions"].items()
                    },
                }
                recgov.save(key, content=content)
            cls._permit_cache[key] = content
        return cls._permit_cache[key]

    @classmethod
    def get_permit_name(cls, permit_id):
        return cls.get_permit_content(permit_id)["name"]

    @classmethod
    def get_permit_divisions(cls, permit_id):
        return cls.permit_division_names(cls.get_permit_content(permit_id))

    @staticmethod
    def permit_division_names(content):
        return {
            str(division_id): info.get("name", str(division_id))
            for division_id, info in content["divisions"].items()
        }

    @classmethod
    def get_permit_availability(cls, permit_id, start_date, end_date):
        type_key = f"metadata/permit-type-{permit_id}.json"
        if type_key in cls._permit_cache or recgov.load(type_key, recgov.STATIC_TTL):
            cls._permit_cache[type_key] = "inyo"
            return cls._get_inyo_permit_availability(permit_id, start_date, end_date)

        availability = {}
        for month_date in _iter_months(start_date, end_date):
            try:
                month = cls._get_permit_month(permit_id, month_date)
            except RecreationRequestError as error:
                if error.status_code != 404:
                    raise
                inyo = cls._get_inyo_permit_availability(permit_id, start_date, end_date)
                recgov.save(type_key, type="inyo")
                cls._permit_cache[type_key] = "inyo"
                return inyo

            for division_id, dates in month.items():
                availability.setdefault(division_id, {}).update(dates)

        return availability

    @classmethod
    def _get_permit_month(cls, permit_id, month_date):
        key = ("permit", str(permit_id), month_date.year, month_date.month)
        if key not in cls._permit_cache:
            def fetch():
                response = cls._send_request(cls.PERMIT_AVAILABILITY_ENDPOINT.format(permit_id=permit_id), {
                    "start_date": formatter.format_date(month_date),
                    "commercial_acct": "false",
                    "is_lottery": "false",
                })
                month = {}
                for division_id, division in response["payload"]["availability"].items():
                    for date, quota in division["date_availability"].items():
                        if quota["remaining"] > 0:
                            month.setdefault(str(division_id), {})[date[:10]] = quota["remaining"]
                return month

            cls._permit_cache[key] = cls._cached_month("permit", permit_id, month_date, fetch)
        return cls._permit_cache[key]

    @classmethod
    def _get_inyo_permit_availability(cls, permit_id, start_date, end_date):
        availability = {}
        for month_date in _iter_months(start_date, end_date):
            for division_id, dates in cls._get_inyo_month(permit_id, month_date).items():
                availability.setdefault(division_id, {}).update(dates)
        return availability

    @classmethod
    def _get_inyo_month(cls, permit_id, month_date):
        key = ("inyo", str(permit_id), month_date.year, month_date.month)
        if key not in cls._permit_cache:
            def fetch():
                last_day = calendar.monthrange(month_date.year, month_date.month)[1]
                response = cls._send_request(cls.PERMIT_INYO_AVAILABILITY_ENDPOINT.format(permit_id=permit_id), {
                    "start_date": month_date.strftime("%Y-%m-%d"),
                    "end_date": month_date.replace(day=last_day).strftime("%Y-%m-%d"),
                    "commercial_acct": "false",
                })
                month = {}
                for date, divisions in response["payload"].items():
                    for division_id, division in divisions.items():
                        quota = division.get("quota_usage_by_member_daily") or division.get("quota_usage_by_group_daily")
                        if quota and quota["remaining"] > 0:
                            month.setdefault(str(division_id), {})[date] = quota["remaining"]
                return month

            cls._permit_cache[key] = cls._cached_month("inyo", permit_id, month_date, fetch)
        return cls._permit_cache[key]

    @classmethod
    def _send_request(cls, url, params):
        try:
            timeout = float(os.environ.get("RECREATION_HTTP_TIMEOUT", DEFAULT_TIMEOUT))
            if not math.isfinite(timeout) or timeout <= 0:
                timeout = DEFAULT_TIMEOUT
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        recgov.before_request()
        resp = cls._session.get(url, params=params, headers=cls.headers, timeout=timeout)
        recgov.record_response(
            resp.status_code, resp.headers.get("Retry-After") if resp.status_code != 200 else None
        )
        if resp.status_code != 200:
            raise RecreationRequestError(
                resp.status_code, f"ERROR, {resp.status_code} code received from {url}: {resp.text}"
            )
        return resp.json()
