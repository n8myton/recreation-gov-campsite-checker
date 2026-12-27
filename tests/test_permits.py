import io
import json
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

import campsite_handler
import permits
import recgov
import telegram_handler
from clients.recreation_client import RecreationClient


START = datetime(2027, 1, 29)
END = datetime(2027, 2, 1)
PERMIT_ID = "445859"
PERMIT_LINK = "https://www.recreation.gov/permits/445859"
WEBHOOK_SECRET = "test-webhook-secret"


def http_response(status_code, payload=None):
    response = Mock(status_code=status_code, text="upstream error")
    response.json.return_value = {"payload": payload}
    return response


def test_standard_availability_checks_each_month(monkeypatch):
    content = {"name": "Wilderness", "divisions": {"10": {"name": "Ridge"}, "11": {}}}
    get = Mock(side_effect=[
        http_response(200, content),
        http_response(200, {"availability": {"10": {"date_availability": {
            "2027-01-29T00:00:00Z": {"remaining": 5},
            "2027-01-30T00:00:00Z": {"remaining": 0},
        }}}}),
        http_response(200, {"availability": {"10": {"date_availability": {
            "2027-02-01T00:00:00Z": {"remaining": 2},
        }}}}),
    ])
    monkeypatch.setattr(RecreationClient._session, "get", get)

    assert RecreationClient.get_permit_name(PERMIT_ID) == "Wilderness"
    assert RecreationClient.get_permit_availability(PERMIT_ID, START, END) == {
        "10": {"2027-01-29": 5, "2027-02-01": 2},
    }
    content_call, *availability_calls = get.call_args_list
    assert content_call.args == ("https://www.recreation.gov/api/permitcontent/445859",)
    for month, request_call in enumerate(availability_calls, 1):
        assert request_call.args == ("https://www.recreation.gov/api/permits/445859/availability/month",)
        assert request_call.kwargs["params"] == {
            "start_date": f"2027-{month:02}-01T00:00:00.000Z",
            "commercial_acct": "false",
            "is_lottery": "false",
        }


def test_standard_404_uses_full_inyo_months_and_merges_availability(monkeypatch):
    get = Mock(side_effect=[
        http_response(404),
        http_response(200, {
            "2027-01-29": {
                "10": {"quota_usage_by_member_daily": {"total": 10, "remaining": 5}},
                "11": {"quota_usage_by_group_daily": {"total": 3, "remaining": 1}},
                "12": {"quota_usage_by_member_daily": {"total": 5, "remaining": 0},
                       "quota_usage_by_group_daily": {"total": 5, "remaining": 1}},
            },
        }),
        http_response(200, {
            "2027-02-01": {"10": {"quota_usage_by_member_daily": {"total": 10, "remaining": 3}}},
        }),
    ])
    monkeypatch.setattr(RecreationClient._session, "get", get)
    assert RecreationClient.get_permit_availability(PERMIT_ID, START, END) == {
        "10": {"2027-01-29": 5, "2027-02-01": 3},
        "11": {"2027-01-29": 1},
    }
    _, first_month, second_month = get.call_args_list
    inyo_url = "https://www.recreation.gov/api/permitinyo/445859/availabilityv2"
    assert first_month.args == second_month.args == (inyo_url,)
    assert first_month.kwargs["params"] == {
        "start_date": "2027-01-01", "end_date": "2027-01-31", "commercial_acct": "false",
    }
    assert second_month.kwargs["params"] == {
        "start_date": "2027-02-01", "end_date": "2027-02-28", "commercial_acct": "false",
    }


def test_inyo_partial_month_query_uses_full_leap_year_february(monkeypatch):
    get = Mock(side_effect=[http_response(404), http_response(200, {})])
    monkeypatch.setattr(RecreationClient._session, "get", get)
    assert RecreationClient.get_permit_availability(
        PERMIT_ID, datetime(2028, 2, 10), datetime(2028, 2, 15),
    ) == {}
    assert get.call_count == 2
    assert get.call_args.args == ("https://www.recreation.gov/api/permitinyo/445859/availabilityv2",)
    assert get.call_args.kwargs["params"] == {
        "start_date": "2028-02-01", "end_date": "2028-02-29", "commercial_acct": "false",
    }


@pytest.mark.parametrize("inyo", [False, True])
def test_overlapping_permit_searches_share_months_across_divisions_and_id_types(monkeypatch, inyo):
    cache = {}
    monkeypatch.setattr(recgov, "_read", cache.get)
    monkeypatch.setattr(recgov, "_write", cache.__setitem__)
    responses = [http_response(200, {"name": "Wilderness", "divisions": {"10": {}, "11": {}}})]
    if inyo:
        responses.append(http_response(404))
    for month in range(1, 4):
        night = f"2027-{month:02}-01"
        availability = {"10": 1, "11": 3}
        if inyo:
            payload = {night: {division: {"quota_usage_by_member_daily": {"remaining": count}}
                               for division, count in availability.items()}}
        else:
            payload = {"availability": {
                division: {"date_availability": {night + "T00:00:00Z": {"remaining": count}}}
                for division, count in availability.items()
            }}
        responses.append(http_response(200, payload))
    get = Mock(side_effect=responses)
    monkeypatch.setattr(RecreationClient._session, "get", get)

    first = permits.check_permit(int(PERMIT_ID), date(2027, 1, 1), date(2027, 2, 1), ["10"])
    second = permits.check_permit(PERMIT_ID, datetime(2027, 2, 1), datetime(2027, 3, 1), ["11"])
    assert first[2] == {"10": {"2027-01-01": 1, "2027-02-01": 1}}
    assert second[2] == {"11": {"2027-02-01": 3, "2027-03-01": 3}}
    month_calls = get.call_args_list[2 if inyo else 1:]
    endpoint = "permitinyo/445859/availabilityv2" if inyo else "permits/445859/availability/month"
    assert [call.args[0] for call in month_calls] == [f"https://www.recreation.gov/api/{endpoint}"] * 3
    assert [call.kwargs["params"]["start_date"][:10] for call in month_calls] == [
        "2027-01-01", "2027-02-01", "2027-03-01",
    ]

    RecreationClient.clear_cache()
    assert permits.check_permit(int(PERMIT_ID), date(2027, 2, 1), date(2027, 3, 1), ["11"]) == second
    assert get.call_count == len(responses)


def test_inyo_month_error_does_not_return_partial_availability(monkeypatch):
    get = Mock(side_effect=[http_response(404), http_response(200, {}), http_response(400)])
    monkeypatch.setattr(RecreationClient._session, "get", get)
    with pytest.raises(RuntimeError, match="400"):
        RecreationClient.get_permit_availability(PERMIT_ID, START, END)
    assert get.call_count == 3


def test_availability_api_error_does_not_trigger_fallback(monkeypatch):
    get = Mock(return_value=http_response(503))
    monkeypatch.setattr(RecreationClient._session, "get", get)
    with pytest.raises(RuntimeError, match="503"):
        RecreationClient.get_permit_availability(PERMIT_ID, START, END)
    assert get.call_count == 1


@pytest.fixture
def permit_api(monkeypatch):
    content = {"name": "Wilderness", "divisions": {"10": {"name": "Ridge"}, "11": {}}}
    monkeypatch.setattr(RecreationClient, "get_permit_content", Mock(return_value=content))
    availability = Mock(return_value={
        "10": {
            "2027-01-28": 5, "2027-01-29": 4, "2027-01-30": 1,
            "2027-01-31": 2, "2027-02-01": 2, "2027-02-02": 5,
        },
        "11": {"2027-01-30": 3},
    })
    monkeypatch.setattr(RecreationClient, "get_permit_availability", availability)
    return availability


def test_permit_filters_and_output(permit_api):
    assert RecreationClient.get_permit_divisions(PERMIT_ID) == {"10": "Ridge", "11": "11"}
    assert permits.get_permit_information(PERMIT_ID, START, END, division_ids=[10], group_size=2) == {
        "10": {"2027-01-29": 4, "2027-01-31": 2, "2027-02-01": 2},
    }
    result = permits.check_permit(PERMIT_ID, START, END, group_size=2, weekends_only=True)
    assert result == (
        2, 2, {"10": {"2027-01-29": 4}, "11": {"2027-01-30": 3}},
        "Wilderness", {"10": "Ridge", "11": "11"},
    )
    output, found = permits.generate_permit_human_output({PERMIT_ID: result}, START, END)
    assert found is True
    assert "Ridge (10)" in output and "2027-01-29: 4 remaining" in output
    output, found = permits.generate_permit_human_output(
        {PERMIT_ID: result}, START, END, show_division_info=False,
    )
    assert found is True and "Ridge" not in output


def test_permit_with_no_matching_divisions(permit_api):
    result = permits.check_permit(PERMIT_ID, START, END, division_ids=["12"])
    assert result[:3] == (0, 2, {})
    output, found = permits.generate_permit_human_output({PERMIT_ID: result}, START, END)
    assert found is False and "No wilderness permits available" in output


@pytest.fixture
def permit_search():
    return {
        "name": "Wilderness Trip", "search_type": "permit", "permits": [PERMIT_ID],
        "start_date": "2027-01-29", "end_date": "2027-02-01", "division_ids": ["10"],
        "group_size": 2, "weekends_only": True, "priority": "high",
    }


def test_process_search_routes_permits_and_reports_division_count(permit_search, permit_api):
    result = campsite_handler.process_search(permit_search)
    assert result == {
        "search_type": "permit", "permits": [PERMIT_ID], "available_count": 1,
        "has_availabilities": True, "search_name": "Wilderness Trip",
        "date_range": "2027-01-29 to 2027-02-01", "priority": "high",
        "camping_output": (
            "Wilderness permit availability from 2027-01-29 to 2027-02-01\n"
            "🏔️ Wilderness (445859): 1 of 2 division(s) available\n"
            "  Ridge (10):\n    2027-01-29: 4 remaining"
        ),
    }
    permit_search["parks"] = permit_search.pop("permits")
    assert campsite_handler.process_search(permit_search) == result


def test_process_permit_search_reports_upstream_error(permit_search, permit_api):
    permit_api.side_effect = RuntimeError("API failed")
    result = campsite_handler.process_search(permit_search)
    assert result["has_availabilities"] is False
    assert result["error"] == "API failed"


@pytest.mark.parametrize("search_type", [None, "campsite"])
def test_process_search_preserves_campsite_behavior(monkeypatch, search_type):
    check_park = Mock(return_value=(1, 2, {}, "Campground"))
    monkeypatch.setattr(campsite_handler, "check_park", check_park)
    search = {"parks": ["232448"], "start_date": "2027-01-29", "end_date": "2027-02-01"}
    if search_type:
        search["search_type"] = search_type
    result = campsite_handler.process_search(search)
    check_park.assert_called_once()
    assert result["parks"] == ["232448"]
    assert result["has_availabilities"] is True
    notify, _, state = campsite_handler.should_notify_availability_change(result, None)
    assert notify and state["site_count"] == 1


def test_should_notify_uses_explicit_permit_count(permit_search, permit_api, monkeypatch):
    extract = Mock(side_effect=AssertionError("permit output should not be parsed for campsite counts"))
    monkeypatch.setattr(campsite_handler, "extract_site_count_from_output", extract)
    monkeypatch.setattr(campsite_handler, "_parse_availability_summary", extract)
    result = campsite_handler.process_search(permit_search)
    notify, reason, state = campsite_handler.should_notify_availability_change(result, None)
    assert (notify, reason, state["site_count"]) == (True, "first_availability_found", 1)
    notify, reason, _ = campsite_handler.should_notify_availability_change(result, state)
    assert (notify, reason) == (False, "availability_unchanged")
    notify, reason, _ = campsite_handler.should_notify_availability_change(
        result, {"has_sites": True, "site_count": 0},
    )
    assert (notify, reason) == (False, "availability_unchanged")


@pytest.fixture
def mock_services(monkeypatch):
    s3 = Mock()
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))
    monkeypatch.setenv("CONFIG_BUCKET", "configs")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "42")
    telegram = Mock(return_value={"ok": True})
    monkeypatch.setattr(campsite_handler, "send_telegram_notification", telegram)
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", telegram)
    return s3, telegram


def mock_config(s3, searches):
    s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps({"searches": searches}).encode())}


def test_scheduled_check_sends_permit_links_and_saves_state(permit_search, permit_api, mock_services, monkeypatch):
    s3, telegram = mock_services
    mock_config(s3, [permit_search])
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_42.json"}]}
    archive_expired_searches = campsite_handler.archive_expired_searches
    monkeypatch.setattr(
        campsite_handler, "archive_expired_searches", lambda config: archive_expired_searches(config, END)
    )
    response = campsite_handler.campsite_checker_handler({}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["notifications_sent"] == 1
    s3.put_object.assert_called_once()
    saved = json.loads(s3.put_object.call_args.kwargs["Body"])
    assert saved["searches"][0]["last_availability_state"]["site_count"] == 1
    message = telegram.call_args.args[2]
    assert "🏔️ PERMITS FOUND!" in message and PERMIT_LINK in message and "/camping/campgrounds/" not in message


def test_notify_user_skips_empty_permit_alert(permit_search, permit_api, mock_services):
    _, telegram = mock_services
    permit_api.return_value = {}
    result = campsite_handler.process_search(permit_search)
    assert result["available_count"] == 0
    assert campsite_handler.notify_user(result, {"_user_id": "42", "searches": [permit_search]}, permit_search) == 0
    telegram.assert_not_called()


def test_manual_check_sends_permit_links(permit_search, permit_api, mock_services, monkeypatch):
    s3, telegram = mock_services
    archive_expired_searches = campsite_handler.archive_expired_searches
    monkeypatch.setattr(
        campsite_handler, "archive_expired_searches", lambda config: archive_expired_searches(config, END)
    )
    mock_config(s3, [permit_search])
    response = campsite_handler.handle_manual_check(
        {"user_id": "42", "telegram_chat_id": 42, "telegram_bot_token": "test-token"}, None,
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["availabilities_found"] == 1
    message = telegram.call_args_list[0].args[2]
    assert "🏔️ PERMITS FOUND!" in message and PERMIT_LINK in message and "/camping/campgrounds/" not in message


@pytest.mark.parametrize(("raw", "expected"), [
    ("445859", "445859"), (PERMIT_LINK, "445859"),
    ("recreation.gov/permits/233262/registration/detailed", "233262"),
    ("https://notrecreation.gov/permits/445859", None),
    ("https://www.recreation.gov/camping/campgrounds/232448", None),
])
def test_parse_permit_input(raw, expected):
    assert telegram_handler.parse_permit_input(raw) == expected


def telegram_event(text):
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET},
        "body": json.dumps({"message": {"chat": {"id": 42}, "from": {"id": 42}, "text": text}}),
    }


@pytest.mark.parametrize(("command", "name", "resource", "divisions"), [
    ("/addpermit", '"Wilderness Trip"', PERMIT_ID, ["10", "11"]),
    ("/addpermit", "Wilderness Trip", PERMIT_LINK, ["10"]),
    ("/add", '"Wilderness Trip"', PERMIT_LINK, []),
])
def test_telegram_add_permit_saves_configuration(mock_services, command, name, resource, divisions):
    s3, telegram = mock_services
    mock_config(s3, [])
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    command_message = " ".join([command, name, day, day, resource, *divisions])
    response = telegram_handler.telegram_bot_handler(telegram_event(command_message), None)
    assert response["statusCode"] == 200
    search = json.loads(s3.put_object.call_args.kwargs["Body"])["searches"][0]
    assert search["name"] == "Wilderness Trip"
    assert search["search_type"] == "permit"
    assert search["permits"] == [PERMIT_ID]
    assert search["division_ids"] == divisions
    assert search["group_size"] == 1 and "parks" not in search
    assert "🏔️ *Permit:*" in telegram.call_args.args[1]


@pytest.mark.parametrize("resource", ["", "not-a-permit", "445859 not-a-division"])
def test_telegram_add_permit_rejects_bad_input(mock_services, resource):
    s3, telegram = mock_services
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    request = telegram_event(f"/addpermit Wilderness Trip {day} {day} {resource}")
    assert telegram_handler.telegram_bot_handler(request, None)["statusCode"] == 200
    s3.put_object.assert_not_called()
    telegram.assert_called_once()


def test_telegram_add_numeric_campground_preserves_campsite_search(mock_services):
    s3, telegram = mock_services
    mock_config(s3, [])
    start = datetime.now() + timedelta(days=1)
    end = start + timedelta(days=2)
    request = telegram_event(f'/add "Campground Trip" {start:%Y-%m-%d} {end:%Y-%m-%d} 232448')
    assert telegram_handler.telegram_bot_handler(request, None)["statusCode"] == 200
    search = json.loads(s3.put_object.call_args.kwargs["Body"])["searches"][0]
    assert search["parks"] == ["232448"] and search["nights"] == 2
    assert "search_type" not in search and "permits" not in search
    assert "🏕️ *Park:* 232448" in telegram.call_args.args[1]


def test_telegram_list_handles_campsites_and_permits(mock_services, permit_search):
    s3, telegram = mock_services
    campsite_search = {
        "name": "Camping", "parks": ["232448"], "start_date": "2027-01-29",
        "end_date": "2027-02-01", "nights": 3,
    }
    mock_config(s3, [campsite_search, permit_search])
    assert telegram_handler.telegram_bot_handler(telegram_event("/list"), None)["statusCode"] == 200
    message = telegram.call_args.args[1]
    assert "🏕️ Parks: 232448" in message and "Nights: 3" in message
    assert "🏔️ Permits: 445859" in message and "Division(s): 10" in message


@pytest.mark.parametrize("command", ["/start", "/help", "/unknown"])
def test_telegram_help_mentions_addpermit(mock_services, command):
    _, telegram = mock_services
    assert telegram_handler.telegram_bot_handler(telegram_event(command), None)["statusCode"] == 200
    assert "/addpermit" in telegram.call_args.args[1]
