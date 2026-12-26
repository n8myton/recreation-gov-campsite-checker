import calendar
import logging
from datetime import datetime

import requests
import user_agent 

from utils import formatter

LOG = logging.getLogger(__name__)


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
    def __init__(self, response, url):
        self.status_code = response.status_code
        super().__init__(
            "failedRequest",
            f"ERROR, {self.status_code} code received from {url}: {response.text}",
        )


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
    
    @classmethod
    def get_availability(cls, park_id, month_date):
        params = {"start_date": formatter.format_date(month_date)}
        LOG.debug(
            "Querying for {} with these params: {}".format(park_id, params)
        )
        url = cls.AVAILABILITY_ENDPOINT.format(park_id=park_id)
        resp = cls._send_request(url, params)
        return resp

    @classmethod
    def get_park_name(cls, park_id):
        resp = cls._send_request(
            cls.MAIN_PAGE_ENDPOINT.format(park_id=park_id), {}
        )
        return resp["campground"]["facility_name"]

    @classmethod
    def get_permit_content(cls, permit_id):
        return cls._send_request(cls.PERMIT_CONTENT_ENDPOINT.format(permit_id=permit_id), {})["payload"]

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
        availability = {}
        url = cls.PERMIT_AVAILABILITY_ENDPOINT.format(permit_id=permit_id)
        for month_date in _iter_months(start_date, end_date):
            try:
                response = cls._send_request(url, {
                    "start_date": formatter.format_date(month_date),
                    "commercial_acct": "false",
                    "is_lottery": "false",
                })
            except RecreationRequestError as error:
                if error.status_code != 404:
                    raise
                return cls._get_inyo_permit_availability(permit_id, start_date, end_date)

            for division_id, division in response["payload"]["availability"].items():
                for date, quota in division["date_availability"].items():
                    if quota["remaining"] > 0:
                        availability.setdefault(str(division_id), {})[date[:10]] = quota["remaining"]

        return availability

    @classmethod
    def _get_inyo_permit_availability(cls, permit_id, start_date, end_date):
        availability = {}
        url = cls.PERMIT_INYO_AVAILABILITY_ENDPOINT.format(permit_id=permit_id)
        for month_date in _iter_months(start_date, end_date):
            last_day = calendar.monthrange(month_date.year, month_date.month)[1]
            response = cls._send_request(url, {
                "start_date": month_date.strftime("%Y-%m-%d"),
                "end_date": month_date.replace(day=last_day).strftime("%Y-%m-%d"),
                "commercial_acct": "false",
            })
            for date, divisions in response["payload"].items():
                for division_id, division in divisions.items():
                    quota = division.get("quota_usage_by_member_daily") or division.get("quota_usage_by_group_daily")
                    if quota and quota["remaining"] > 0:
                        availability.setdefault(str(division_id), {})[date] = quota["remaining"]
        return availability

    @classmethod
    def _send_request(cls, url, params):
        resp = requests.get(url, params=params, headers=cls.headers)
        if resp.status_code != 200:
            raise RecreationRequestError(resp, url)
        return resp.json()
