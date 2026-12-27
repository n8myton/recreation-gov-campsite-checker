import io
import json
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError

import pytest

import camping
import campsite_handler
import mini_app
import recgov
from clients.recreation_client import RecreationClient, RecreationRequestError

READ, WRITE, IS_QUIET_HOURS = recgov._read, recgov._write, recgov.is_quiet_hours
TODAY = date(2027, 3, 10)
MARCH, APRIL, MAY = datetime(2027, 3, 1), datetime(2027, 4, 1), datetime(2027, 5, 1)
CAMPSITES = {"1": {
    "campsite_id": "1", "campsite_type": "STANDARD", "site": "001", "loop": "A", "quantities": {},
    "availabilities": {"2027-03-12T00:00:00Z": "Available", "2027-03-13T00:00:00Z": "Reserved"},
}}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body.encode() if isinstance(Body, str) else Body

    def list_objects_v2(self, Bucket, Prefix):
        return {"Contents": [{"Key": key} for key in self.objects if key.startswith(Prefix)]}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0
        self.sleeps = []

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def response(status=200, payload=None, headers=None):
    return Mock(status_code=status, headers=headers or {}, text="body", json=Mock(return_value=payload or {}))


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(recgov, "time", clock)
    monkeypatch.setattr(recgov, "today", lambda: TODAY)
    return clock


@pytest.fixture
def s3(monkeypatch, clock):
    store = FakeS3()
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    monkeypatch.setattr(recgov, "_read", READ)
    monkeypatch.setattr(recgov, "_write", WRITE)
    monkeypatch.setattr(recgov, "_s3", store)
    return store


@pytest.fixture
def upstream(monkeypatch):
    get = Mock(return_value=response(payload={"campsites": CAMPSITES}))
    monkeypatch.setattr(RecreationClient._session, "get", get)
    return get


def next_invocation(max_age=None):
    RecreationClient.clear_cache()
    recgov.begin(max_age=max_age)


@pytest.mark.parametrize("month, minutes", [(MARCH, 5), (APRIL, 5), (MAY, 30)])
def test_near_and_far_months_are_polled_on_their_own_cadence(s3, clock, upstream, month, minutes):
    RecreationClient.get_availability("123", month)
    for _ in range(minutes - 1):
        clock.now += 60
        next_invocation()
        RecreationClient.get_availability("123", month)
    assert upstream.call_count == 1
    clock.now += 60
    next_invocation()
    RecreationClient.get_availability("123", month)
    assert upstream.call_count == 2


def test_manual_check_bypasses_cadence_and_cache_is_trimmed(s3, clock, upstream):
    RecreationClient.get_availability("123", MAY)
    clock.now += recgov.MANUAL_TTL + 1
    next_invocation(recgov.MANUAL_TTL)
    RecreationClient.get_availability("123", MAY)
    assert upstream.call_count == 2
    next_invocation()
    cached = RecreationClient.get_availability("123", MAY)["campsites"]["1"]
    assert cached["availabilities"] == {"2027-03-12T00:00:00Z": "Available"}
    assert "quantities" not in cached
    assert upstream.call_count == 2


def test_fetches_are_deduplicated_across_id_and_date_types(upstream):
    RecreationClient.get_availability("123", MARCH)
    RecreationClient.get_availability(123, datetime(2027, 3, 1, 12))
    assert upstream.call_count == 1


def test_http_errors_wait_for_the_next_slot(s3, clock, upstream):
    upstream.return_value = response(503)
    for _ in range(2):
        with pytest.raises(RecreationRequestError) as error:
            RecreationClient.get_availability("123", MARCH)
        assert error.value.status_code == 503
        next_invocation()
    assert upstream.call_count == 1


def test_requests_are_spaced(monkeypatch, clock, upstream):
    monkeypatch.setattr(recgov, "SPACING", (1.0, 1.5))
    for park in ("1", "2", "3"):
        RecreationClient.get_availability(park, MARCH)
    assert len(clock.sleeps) == 2
    assert all(1.0 <= pause <= 1.5 for pause in clock.sleeps)


def test_requests_stop_before_the_lambda_deadline(clock, upstream):
    recgov.begin(remaining_seconds=recgov.DEADLINE_RESERVE - 1)
    with pytest.raises(recgov.Deferred):
        RecreationClient.get_availability("123", MARCH)
    upstream.assert_not_called()


def test_429_backs_off_doubles_and_resets(s3, clock, upstream):
    upstream.return_value = response(429)
    waits = []
    for _ in range(3):
        next_invocation(0)
        with pytest.raises(RecreationRequestError):
            RecreationClient.get_availability("123", MARCH)
        state = json.loads(s3.objects["users/_recgov/backoff.json"])
        waits.append(state["until"] - clock.now)
        next_invocation(0)
        with pytest.raises(recgov.Blocked):
            RecreationClient.get_availability("456", MARCH)
        recgov.record_response(200)
        assert json.loads(s3.objects["users/_recgov/backoff.json"]) == state
        clock.now = state["until"]
    assert waits == [300, 600, 1200]
    assert upstream.call_count == 3
    upstream.return_value = response(payload={"campsites": {}})
    next_invocation(0)
    RecreationClient.get_availability("123", MARCH)
    recovered = json.loads(s3.objects["users/_recgov/backoff.json"])
    assert "status" not in recovered
    assert recovered["last_ok_at"] == clock.now


def test_success_refreshes_shared_backoff_without_writing_during_pause(s3, clock, monkeypatch):
    recgov.record_response(200)
    remote = {"status": 429, "until": clock.now + 900, "failures": 3,
              "last_error_at": clock.now + 1, "notified": True}
    s3.objects["users/_recgov/backoff.json"] = json.dumps(remote).encode()
    clock.now += 2
    write = Mock(wraps=recgov._write)
    monkeypatch.setattr(recgov, "_write", write)
    recgov.record_response(200)
    write.assert_not_called()
    assert json.loads(s3.objects["users/_recgov/backoff.json"]) == remote
    with pytest.raises(recgov.Blocked):
        recgov.before_request()


def test_retry_after_is_honored(s3, clock, upstream):
    upstream.return_value = response(429, headers={"Retry-After": "900"})
    with pytest.raises(RecreationRequestError):
        RecreationClient.get_availability("123", MARCH)
    assert recgov._backoff["until"] - clock.now == 900


@pytest.mark.parametrize("header, wait", [
    ("Thu, 01 Jan 2099 00:00:00 GMT", 4070908800 - 1_000_000),
    ("Thu, 01 Jan 1970 00:00:00 GMT", 300),
    ("soon", 300),
])
def test_retry_after_accepts_http_dates(s3, clock, upstream, header, wait):
    upstream.return_value = response(429, headers={"Retry-After": header})
    with pytest.raises(RecreationRequestError):
        RecreationClient.get_availability("123", MARCH)
    assert recgov._backoff["until"] - clock.now == wait


def test_403_notifies_enabled_telegram_users_once_per_block(s3, clock, upstream, monkeypatch):
    s3.objects["users/telegram_11.json"] = b"{}"
    s3.objects["users/telegram_22.json"] = b'{"notification_settings": {"telegram_enabled": false}}'
    s3.objects["users/telegram_33.json"] = b'{"settings": {"notifications": {"api_alerts": false}}}'
    s3.objects["users/telegram_11_notifications.json"] = b"[]"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    send = MagicMock()
    monkeypatch.setattr(recgov.urllib.request, "urlopen", send)
    record = Mock()
    monkeypatch.setattr(recgov, "record_notification", record)
    upstream.return_value = response(403)
    for _ in range(2):
        next_invocation()
        with pytest.raises(RecreationRequestError):
            RecreationClient.get_availability("123", MARCH)
        clock.now = recgov._backoff["until"]
    assert send.call_count == 1
    assert b"chat_id=11" in send.call_args.kwargs["data"]
    assert b"403" in send.call_args.kwargs["data"]
    assert record.call_args.args[:2] == ("bucket", "11")
    recgov.record_response(429)
    assert send.call_count == 2
    assert b"429" in send.call_args.kwargs["data"]


def test_403_pause_is_saved_before_the_notice_is_sent(s3, monkeypatch):
    saved = []
    monkeypatch.setattr(recgov, "_notify_api_backoff",
                        lambda status, wait: saved.append(json.loads(s3.objects["users/_recgov/backoff.json"])) or True)
    recgov.record_response(403)
    assert saved[0]["status"] == 403
    assert saved[0]["notified"] is False
    assert json.loads(s3.objects["users/_recgov/backoff.json"]) == {**saved[0], "notified": True}


def test_blocked_searches_are_transient_and_keep_state(upstream, monkeypatch):
    upstream.return_value = response(403)
    search = {"name": "A", "parks": ["123"], "start_date": "2099-03-12", "end_date": "2099-03-13",
              "last_availability_state": {"has_sites": True, "site_count": 1}}
    send = Mock()
    monkeypatch.setattr(campsite_handler, "send_telegram_notification", send)
    for _ in range(2):  # the 403 itself, then the backoff
        result = campsite_handler.process_search(search)
        assert result["transient"] is True
        assert campsite_handler.notify_user(result, {}, search) == 0
    assert search["last_availability_state"] == {"has_sites": True, "site_count": 1}
    send.assert_not_called()
    assert upstream.call_count == 1


def test_manual_check_reports_unchecked_searches(monkeypatch):
    monkeypatch.setattr(campsite_handler, "process_search", lambda search: {
        "search_name": "A", "error": "blocked", "transient": True, "has_availabilities": False,
    })
    send = Mock()
    monkeypatch.setattr(campsite_handler, "send_telegram_notification", send)
    config = {"searches": [{"name": "A", "enabled": True, "end_date": "2099-01-01"}]}
    result = campsite_handler.handle_manual_check({
        "user_id": "1", "telegram_bot_token": "token", "telegram_chat_id": "1", "user_config": config,
    }, None)
    summary = send.call_args.args[2]
    assert "couldn't be checked" in summary
    assert "No availability" not in summary
    assert json.loads(result["body"])["errors"] == 0


@pytest.mark.parametrize("utc_hour, quiet", [(6, False), (7, True), (13, True), (14, False)])
def test_quiet_hours_are_11pm_to_6am_pacific(utc_hour, quiet):
    moment = datetime(2027, 1, 15, utc_hour, tzinfo=recgov.ZoneInfo("UTC"))
    assert IS_QUIET_HOURS(moment) is quiet


def test_quiet_hours_skip_scheduled_runs_but_not_manual_checks(monkeypatch):
    monkeypatch.setattr(recgov, "is_quiet_hours", lambda: True)
    users = Mock(return_value=[{"searches": [{"name": "Legacy search"}]}])
    manual = Mock(return_value={"statusCode": 200})
    monkeypatch.setattr(campsite_handler, "get_all_user_configs", users)
    monkeypatch.setattr(campsite_handler, "handle_manual_check", manual)
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    result = campsite_handler.campsite_checker_handler({}, None)
    assert json.loads(result["body"])["message"] == "Quiet hours"
    users.assert_called_once_with("bucket")
    campsite_handler.campsite_checker_handler({"manual_check": True, "user_id": "1"}, None)
    manual.assert_called_once()


def test_api_health_reports_shared_backoff_and_recovery(s3, clock, monkeypatch):
    assert recgov.get_api_health() == {"state": "ok", "status": None, "failures": 0,
                                       "retry_until": None, "last_ok_at": None, "last_error_at": None}
    monkeypatch.setattr(recgov, "_notify_api_backoff", lambda _status, _wait: False)
    recgov.record_response(200)
    first_ok = clock.now
    for status, label in [(429, "throttled"), (403, "blocked")]:
        clock.now += 1
        recgov.record_response(status)
        health = recgov.get_api_health()
        assert health["state"] == label and health["status"] == status
        assert health["last_error_at"] == clock.now
        assert health["last_ok_at"] == first_ok
        clock.now = health["retry_until"]
        assert recgov.get_api_health()["state"] == "ok"
    recgov.record_response(200)
    assert recgov.get_api_health()["failures"] == 0
    assert recgov.get_api_health()["last_ok_at"] == clock.now


def test_static_metadata_is_cached_in_s3(s3, upstream):
    upstream.side_effect = [
        response(payload={"campground": {"facility_name": "Pines"}}),
        response(payload={"payload": {"name": "Whitney", "rules": "long",
                                      "divisions": {"7": {"name": "Trail", "description": "long"}}}}),
    ]
    for _ in range(2):
        next_invocation()
        assert RecreationClient.get_park_name("123") == "Pines"
        assert RecreationClient.get_permit_name("9") == "Whitney"
        assert RecreationClient.get_permit_divisions("9") == {"7": "Trail"}
    assert upstream.call_count == 2


def test_inyo_permit_type_is_cached(s3, clock, upstream):
    inyo = {"payload": {"2027-03-12": {"7": {"quota_usage_by_member_daily": {"remaining": 2}}}}}
    upstream.side_effect = [response(404), response(payload=inyo), response(payload=inyo)]
    start, end = datetime(2027, 3, 12), datetime(2027, 3, 13)
    expected = {"7": {"2027-03-12": 2}}
    assert RecreationClient.get_permit_availability("9", start, end) == expected
    clock.now += recgov.NEAR_TTL
    next_invocation()
    assert RecreationClient.get_permit_availability("9", start, end) == expected
    assert ["permitinyo" in call.args[0] for call in upstream.call_args_list] == [False, True, True]


def test_past_months_are_not_fetched(monkeypatch):
    fetch = Mock(return_value={"campsites": {}})
    monkeypatch.setattr(RecreationClient, "get_availability", fetch)
    camping.get_park_information("123", datetime(2027, 1, 5), datetime(2027, 4, 5), not_before=TODAY)
    assert [call.args[1] for call in fetch.call_args_list] == [MARCH, APRIL]


@pytest.mark.parametrize("start, expected", [(-20, 0), (3, 3)])
def test_permit_searches_start_no_earlier_than_today(monkeypatch, start, expected):
    monkeypatch.setattr(recgov, "today", lambda: TODAY)
    check = Mock(side_effect=ValueError("stop"))
    monkeypatch.setattr(campsite_handler, "check_permit", check)
    monkeypatch.setattr(campsite_handler, "PERMITS_AVAILABLE", True)
    campsite_handler.process_search({
        "search_type": "permit", "permits": ["9"],
        "start_date": str(TODAY + timedelta(days=start)), "end_date": str(TODAY + timedelta(days=5)),
    })
    assert check.call_args.args[1].date() == TODAY + timedelta(days=expected)


def test_mini_app_check_reuses_what_campbot_fetched(s3, upstream, monkeypatch):
    urlopen = Mock()
    monkeypatch.setattr(mini_app, "urlopen", urlopen)
    RecreationClient.get_availability("123", MARCH)
    recgov.set_max_age(recgov.MANUAL_TTL)
    result = mini_app.fetch_campground_availability("123", "2027-03-12", "2027-03-14")
    assert result
    urlopen.assert_not_called()


def test_mini_app_fetches_are_cached_and_shared(s3, clock, monkeypatch):
    urlopen = Mock(side_effect=lambda *_a, **_k: io.StringIO(json.dumps({"campsites": CAMPSITES})))
    monkeypatch.setattr(mini_app, "urlopen", urlopen)
    recgov.set_max_age(recgov.BROWSE_TTL)
    mini_app.fetch_availability_month("123", date(2027, 3, 1))
    mini_app.fetch_availability_month("123", date(2027, 3, 1))
    RecreationClient.get_availability("123", MARCH)
    assert urlopen.call_count == 1
    clock.now += recgov.BROWSE_TTL
    mini_app.fetch_availability_month("123", date(2027, 3, 1))
    assert urlopen.call_count == 2


def test_mini_app_429_starts_the_shared_backoff(s3, monkeypatch):
    urlopen = Mock(side_effect=HTTPError("url", 429, "Too Many", {}, None))
    monkeypatch.setattr(mini_app, "urlopen", urlopen)
    with pytest.raises(HTTPError):
        mini_app.fetch_availability_month("123", date(2027, 3, 1))
    with pytest.raises(recgov.Blocked):
        mini_app.fetch_availability_month("456", date(2027, 3, 1))
    assert urlopen.call_count == 1
