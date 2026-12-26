import json
from datetime import date
from unittest.mock import Mock

import pytest

import camping
import campsite_handler as handler


@pytest.fixture
def search(monkeypatch):
    park_info = {
        "1": ["2026-07-03T00:00:00Z"],
        "2": ["2026-07-04T00:00:00Z"],
    }
    monkeypatch.setattr(camping, "get_park_information", Mock(return_value=park_info))
    monkeypatch.setattr(camping.RecreationClient, "get_park_name", Mock(return_value="Test: Park"))
    return {
        "name": "Weekend",
        "parks": [42],
        "start_date": "2026-07-02",
        "end_date": "2026-07-07",
        "nights": 2,
        "allow_mixed_sites": True,
    }


def test_scheduled_mixed_only_alert_has_legs_without_counting_them_as_sites(
    search, monkeypatch
):
    result = handler.process_search(search)
    assert result["has_availabilities"]
    assert handler.extract_site_count_from_output(result["camping_output"]) == 0

    notify = Mock(return_value={"ok": True})
    monkeypatch.setattr(handler, "send_telegram_notification", notify)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    user = {
        "_user_id": "123",
        "searches": [dict(search, last_availability_state={"has_sites": True, "site_count": 2})],
    }
    assert handler.notify_user(result, user, user["searches"][0]) == 1
    assert result["notification_reason"] == "new_mixed_site_plans"
    message = notify.call_args.args[2]
    assert "1 mixed-site plan(s) available in Test: Park" in message
    assert "0 site(s)" not in message
    assert "Site 1: 2026-07-03 -&gt; 2026-07-04" in message
    assert "Site 2: 2026-07-04 -&gt; 2026-07-05" in message
    assert "recreation.gov/camping/campgrounds/42" in message

    _, _, state = handler.should_notify_availability_change(result, None)
    assert state["site_count"] == 0
    assert not handler.should_notify_availability_change(result, state)[0]


def test_first_single_site_triggers_alert_after_mixed_only_availability(search, monkeypatch):
    mixed_only = handler.process_search(search)
    _, _, previous_state = handler.should_notify_availability_change(mixed_only, None)
    assert previous_state["has_mixed_site_plans"]
    assert previous_state["site_count"] == 0

    park_info = {
        "1": ["2026-07-02T00:00:00Z", "2026-07-03T00:00:00Z"],
        "2": ["2026-07-04T00:00:00Z"],
    }
    monkeypatch.setattr(camping, "get_park_information", Mock(return_value=park_info))
    result = handler.process_search(search)
    should_notify, reason, state = handler.should_notify_availability_change(
        result, previous_state
    )
    assert should_notify
    assert reason == "new_single_site_availability"
    assert state["site_count"] == 1
    assert state["has_mixed_site_plans"]


def test_manual_check_sends_mixed_plan_details(search, monkeypatch):
    archive_expired_searches = handler.archive_expired_searches
    monkeypatch.setattr(
        handler, "archive_expired_searches", lambda config: archive_expired_searches(config, date(2026, 7, 2))
    )
    monkeypatch.setattr(handler, "load_user_config", Mock(return_value={"searches": [search]}))
    is_search_expired = handler.is_search_expired
    monkeypatch.setattr(
        handler, "is_search_expired", lambda search, _: is_search_expired(search, date(2026, 7, 1))
    )
    notify = Mock()
    monkeypatch.setattr(handler, "send_telegram_notification", notify)
    response = handler.lambda_handler({
        "manual_check": True,
        "user_id": "123",
        "telegram_chat_id": "123",
        "telegram_bot_token": "test-token",
    }, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["availabilities_found"] == 1
    message = notify.call_args_list[0].args[2]
    assert "1 mixed-site plan(s) available" in message
    assert "Site 1: 2026-07-03 -&gt; 2026-07-04" in message


def test_alert_formats_both_types_and_counts_only_single_sites(search, monkeypatch):
    monkeypatch.setattr(camping, "get_park_information", Mock(return_value={
        "1": ["2026-07-02T00:00:00Z", "2026-07-03T00:00:00Z"],
        "2": ["2026-07-04T00:00:00Z"],
    }))
    result = handler.process_search(search)
    assert handler.extract_site_count_from_output(result["camping_output"]) == 1
    message, _, _ = handler.format_campsite_availability_message(
        result["camping_output"], result["has_availabilities"]
    )
    assert "1 site(s) available in Test: Park" in message
    assert "1 mixed-site plan(s) available in Test: Park" in message


def test_search_without_opt_in_does_not_report_mixed_availability(search):
    del search["allow_mixed_sites"]
    result = handler.process_search(search)
    assert not result["has_availabilities"]
    assert handler.format_campsite_availability_message(result["camping_output"], False) == (
        None, None, 0
    )


def test_search_api_failure_does_not_report_availability(search, monkeypatch):
    monkeypatch.setattr(camping, "get_park_information", Mock(side_effect=RuntimeError("offline")))
    result = handler.process_search(search)
    assert result == {"search_name": "Weekend", "has_availabilities": False, "error": "offline"}
