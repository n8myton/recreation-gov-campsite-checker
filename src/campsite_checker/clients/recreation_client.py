import logging
import math
import os

import requests
import user_agent 

from utils import formatter

LOG = logging.getLogger(__name__)
DEFAULT_TIMEOUT = 10


class RecreationClient:

    BASE_URL = "https://www.recreation.gov"
    AVAILABILITY_ENDPOINT = (
        BASE_URL + "/api/camps/availability/campground/{park_id}/month"
    )
    MAIN_PAGE_ENDPOINT = BASE_URL + "/api/camps/campgrounds/{park_id}"

    headers = {"User-Agent": user_agent.generate_user_agent() }
    _session = requests.Session()
    _availability_cache = {}
    _park_name_cache = {}

    @classmethod
    def clear_cache(cls):
        cls._availability_cache.clear()
        cls._park_name_cache.clear()
    
    @classmethod
    def get_availability(cls, park_id, month_date):
        key = (park_id, month_date)
        if key in cls._availability_cache:
            return cls._availability_cache[key]

        params = {"start_date": formatter.format_date(month_date)}
        LOG.debug(
            "Querying for {} with these params: {}".format(park_id, params)
        )
        url = cls.AVAILABILITY_ENDPOINT.format(park_id=park_id)
        resp = cls._send_request(url, params)
        cls._availability_cache[key] = resp
        return resp

    @classmethod
    def get_park_name(cls, park_id):
        if park_id not in cls._park_name_cache:
            resp = cls._send_request(
                cls.MAIN_PAGE_ENDPOINT.format(park_id=park_id), {}
            )
            cls._park_name_cache[park_id] = resp["campground"]["facility_name"]
        return cls._park_name_cache[park_id]

    @classmethod
    def _send_request(cls, url, params):
        try:
            timeout = float(os.environ.get("RECREATION_HTTP_TIMEOUT", DEFAULT_TIMEOUT))
            if not math.isfinite(timeout) or timeout <= 0:
                timeout = DEFAULT_TIMEOUT
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        resp = cls._session.get(url, params=params, headers=cls.headers, timeout=timeout)
        if resp.status_code != 200:
            raise RuntimeError(
                "failedRequest",
                "ERROR, {status_code} code received from {url}: {resp_text}".format(
                    status_code=resp.status_code, url=url, resp_text=resp.text
                ),
            )
        return resp.json()
