import json
from datetime import date, datetime, timezone
from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

import camping
import campsite_handler as handler
import notification_history


@pytest.mark.parametrize("error_code", ["NoSuchKey", "AccessDenied"])
def test_notification_history_cap_empty_and_write_conflict(monkeypatch, error_code):
    s3 = Mock()
    monkeypatch.setattr(notification_history.boto3, "client", lambda _: s3)
    not_found = ClientError({"Error": {"Code": error_code}}, "GetObject")
    s3.get_object.side_effect = not_found
    assert handler.load_notifications("bucket", 12) == []
    old = [{"timestamp": f"2026-01-01T00:00:{i:02}Z"} for i in range(50)]
    entry = {"timestamp": "2026-01-01T00:01:00Z", "message": "open"}
    s3.get_object.side_effect = [
        not_found, {"Body": BytesIO(json.dumps(old).encode()), "ETag": "version"},
    ]
    s3.put_object.side_effect = [ClientError({"Error": {"Code": "412"}}, "PutObject"), None]
    assert handler.record_notification("bucket", 12, entry)
    first, second = [item.kwargs for item in s3.put_object.call_args_list]
    assert first["IfNoneMatch"] == "*" and second["IfMatch"] == "version"
    assert second["Key"] == "users/telegram_12_notifications.json"
    entries = json.loads(second["Body"])
    assert entries == [entry, *reversed(old[1:])]
    s3.get_object.side_effect = OSError("offline")
    assert not handler.record_notification("bucket", 12, entry)


def test_planned_permit_reminders_are_opt_in_and_deduplicated(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(handler.recgov, "now", lambda: datetime(2026, 1, 1, 7, tzinfo=handler.recgov.PACIFIC))
    s3 = Mock()
    monkeypatch.setattr(handler.boto3, "client", lambda _: s3)
    send = Mock(return_value={"ok": True})
    record = Mock()
    monkeypatch.setattr(handler, "send_telegram_notification", send)
    monkeypatch.setattr(handler, "record_delivered_notification", record)
    assert handler.send_planned_permit_reminders("bucket", {"_user_id": "12"}) == 0
    send.assert_not_called()
    config = {"_user_id": "12", "settings": {"permit_reminders": {
        "weekends": True, "date": "2026-01-01", "permit_id": "445860",
    }}}
    assert handler.send_planned_permit_reminders("bucket", config) == 2
    assert all(item.kwargs["IfNoneMatch"] == "*" for item in s3.put_object.call_args_list)
    assert "https://www.recreation.gov/permits/445860" in send.call_args_list[0].args[2]
    assert record.call_count == 2
    s3.put_object.side_effect = ClientError({"Error": {"Code": "412"}}, "PutObject")
    assert handler.send_planned_permit_reminders("bucket", config) == 0
    assert send.call_count == 2
    s3.head_object.assert_not_called()
    s3.delete_object.assert_not_called()


@pytest.mark.parametrize("failed_delivery", [None, {"ok": False}, OSError("Telegram unavailable")])
def test_failed_permit_reminder_releases_claim_for_retry(monkeypatch, failed_delivery):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(handler.recgov, "now", lambda: datetime(2026, 1, 1, 7, tzinfo=handler.recgov.PACIFIC))
    s3 = Mock()
    monkeypatch.setattr(handler.boto3, "client", lambda _: s3)
    sender = Mock(side_effect=[failed_delivery, {"ok": True}])
    s3.attach_mock(sender, "telegram_send")
    history = Mock()
    monkeypatch.setattr(handler, "send_telegram_notification", sender)
    monkeypatch.setattr(handler, "record_delivered_notification", history)
    config = {"_user_id": "12", "settings": {"permit_reminders": {"weekends": True}}}
    assert handler.send_planned_permit_reminders("bucket", config) == 0
    key = "users/permit-reminders/12/2026-01-01/weekend"
    s3.delete_object.assert_called_once_with(Bucket="bucket", Key=key)
    assert [entry[0] for entry in s3.mock_calls] == ["put_object", "telegram_send", "delete_object"]
    history.assert_not_called()
    assert handler.send_planned_permit_reminders("bucket", config) == 1
    assert s3.put_object.call_count == 2
    assert s3.delete_object.call_count == 1
    history.assert_called_once()
    assert sender.call_count == 2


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


@pytest.mark.parametrize("alerts,favorites", [
    ({}, [{"id": "42"}]),
    ({"enabled": False, "weeks": 4}, [{"id": "42"}]),
    ({"enabled": True, "weeks": 4}, []),
])
def test_favorite_weekends_skipped(alerts, favorites, monkeypatch):
    config = {"searches": [], "favorites": favorites, "favorite_weekend_alerts": alerts}
    assert handler.build_favorite_weekend_search(config) is None
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    monkeypatch.setattr(handler, "get_all_user_configs", Mock(return_value=[config]))
    process = Mock()
    monkeypatch.setattr(handler, "process_search", process)
    response = handler.campsite_checker_handler({}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["total_searches"] == 0
    process.assert_not_called()


@pytest.mark.parametrize("day,start,end", [
    (3, "2026-07-03", "2026-07-10"),
    (4, "2026-07-03", "2026-07-11"),
    (5, "2026-07-05", "2026-07-12"),
])
def test_favorite_weekend_window_preserves_friday_on_utc_saturday(day, start, end, monkeypatch):
    config = {
        "favorites": [{"id": "42"}],
        "favorite_weekend_alerts": {"enabled": True, "weeks": 1},
    }
    now = Mock(return_value=datetime(2026, 7, day, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(handler, "datetime", Mock(now=now))
    generated = handler.build_favorite_weekend_search(config)
    assert (generated["start_date"], generated["end_date"]) == (start, end)
    now.assert_called_once_with(timezone.utc)
    explicit = handler.build_favorite_weekend_search(config, date(2026, 7, 4))
    assert (explicit["start_date"], explicit["end_date"]) == ("2026-07-04", "2026-07-11")


@pytest.mark.parametrize("valid_favorite", [True, False])
def test_favorite_weekend_park_failures(valid_favorite, search, monkeypatch, caplog):
    config = {
        "favorites": [{"id": "404"}, {"id": "42"}],
        "favorite_weekend_alerts": {"enabled": True},
        "_user_id": "123",
    }
    weekend_search = handler.build_favorite_weekend_search(config, date(2026, 7, 2))

    def get_park_information(park_id, *_args, **_kwargs):
        if park_id == "404" or not valid_favorite:
            raise RuntimeError("404: Campground not found")
        return {"1": ["2026-07-03T00:00:00Z", "2026-07-04T00:00:00Z"]}

    monkeypatch.setattr(camping, "get_park_information", get_park_information)
    result = handler.process_search(weekend_search, favorite_weekends=True)
    assert "Could not check favorite campground 404: 404: Campground not found" in caplog.text
    assert result["has_availabilities"] == valid_favorite
    if not valid_favorite:
        assert result["error"] == "404: Campground not found"
        return
    assert "error" not in result
    assert result["favorite_weekends"] == ["42:2026-07-03"]
    assert result["parks"] == ["42"]
    send = Mock(return_value={"ok": True})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(handler, "send_telegram_notification", send)
    assert handler.notify_user(result, config, weekend_search) == 1
    assert "campgrounds/42" in send.call_args.args[2]
    assert "campgrounds/404" not in send.call_args.args[2]


def test_favorite_weekend_dedup_survives_partial_failure(search, monkeypatch):
    config = {
        "favorites": [{"id": "42"}, {"id": "43"}],
        "favorite_weekend_alerts": {"enabled": True},
        "_user_id": "123",
    }
    weekend_search = handler.build_favorite_weekend_search(config, date(2026, 7, 2))
    send = Mock(return_value={"ok": True})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(handler, "send_telegram_notification", send)
    park_info = {
        "42": {"1": ["2026-07-03T00:00:00Z", "2026-07-04T00:00:00Z"]},
        "43": {},
    }

    def get_park_information(park_id, *_args, **_kwargs):
        info = park_info[park_id]
        if info is None:
            raise RuntimeError("429: Too Many Requests")
        return info

    monkeypatch.setattr(camping, "get_park_information", get_park_information)

    def check():
        result = handler.process_search(weekend_search, favorite_weekends=True)
        return handler.notify_user(result, config, weekend_search), result

    assert check()[0] == 1
    original = park_info["42"]
    park_info["42"] = None
    sent, partial = check()
    assert partial["failed_parks"] == ["42"]
    assert not partial["has_availabilities"]
    assert sent == 0
    assert weekend_search["last_availability_state"]["favorite_weekends"] == ["42:2026-07-03"]
    park_info["42"] = original
    assert check()[0] == 0
    send.assert_called_once()


def test_scheduled_favorite_weekends_persist_and_notify_for_new_combos(search, monkeypatch):
    config = {
        "searches": [], "favorites": [{"id": "42"}],
        "favorite_weekend_alerts": {"enabled": True, "weeks": 12},
    }
    build_search = handler.build_favorite_weekend_search
    reference = date(2026, 7, 2)
    assert build_search(config, reference) == {
        "name": "Favorite campgrounds (Fri–Sat)", "parks": ["42"],
        "start_date": "2026-07-02", "end_date": "2026-09-24", "nights": 2,
        "weekends_only": True, "allow_mixed_sites": False, "last_availability_state": None,
    }
    monkeypatch.setattr(handler, "build_favorite_weekend_search", lambda user: build_search(user, reference))
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    key = "users/telegram_123.json"
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": key}]}
    s3.get_object.side_effect = lambda **_: {"Body": BytesIO(json.dumps(config).encode())}
    s3.put_object.side_effect = lambda **kwargs: config.update(json.loads(kwargs["Body"]))
    monkeypatch.setattr(handler.boto3, "client", Mock(return_value=s3))
    send = Mock(return_value={"ok": True})
    monkeypatch.setattr(handler, "send_telegram_notification", send)

    def check(expected_alerts):
        response = handler.campsite_checker_handler({}, None)
        assert response["statusCode"] == 200
        summary = json.loads(response["body"])
        assert summary["total_searches"] == 1
        assert summary["notifications_sent"] == expected_alerts
        return config["favorite_weekend_alerts"]["last_availability_state"]

    # The fixture has Friday and Saturday open at different sites, which must not count.
    assert not check(0)["has_sites"]
    campground = camping.get_park_information
    campground.return_value = {"1": ["2026-07-03T00:00:00Z", "2026-07-04T00:00:00Z"]}
    state = check(1)
    assert state["favorite_weekends"] == ["42:2026-07-03"]
    assert state["site_count"] == 1
    assert "Favorite campgrounds (Fri–Sat)" in send.call_args.args[2]
    assert check(0) == state
    assert s3.put_object.call_count == 2
    campground.return_value = {"1": ["2026-07-10T00:00:00Z", "2026-07-11T00:00:00Z"]}
    assert check(1)["favorite_weekends"] == ["42:2026-07-10"]
    assert send.call_count == 2
    assert s3.put_object.call_count == 3
    campground.side_effect = RuntimeError("429: Too Many Requests")
    assert check(0)["favorite_weekends"] == ["42:2026-07-10"]
    assert s3.put_object.call_count == 3


def test_build_favorite_permit_weekend_searches():
    config = {
        "favorite_permits": [
            {"permit_id": "445856", "division_id": "8562", "permit_name": "Humboldt-Toiyabe"},
            {"permit_id": "445856", "division_id": "8561"},
            {"permit_id": "233262", "division_id": "451"},
            {"permit_id": "233262", "division_id": None},
        ],
        "favorite_permit_weekend_alerts": {
            "enabled": True, "weeks": 2, "group_size": 3,
            "last_availability_states": {"445856": {"has_sites": True}},
        },
    }
    reference = date(2026, 7, 2)
    hulk, inyo = handler.build_favorite_permit_weekend_searches(config, reference)
    assert hulk == {
        "name": "Humboldt-Toiyabe · Favorite permits (Fri–Sat)", "search_type": "permit",
        "permits": ["445856"], "division_ids": ["8562", "8561"], "start_date": "2026-07-02",
        "end_date": "2026-07-16", "weekends_only": True, "group_size": 3,
        "last_availability_state": {"has_sites": True},
    }
    assert inyo["division_ids"] == []
    assert inyo["last_availability_state"] is None
    assert handler.build_favorite_permit_weekend_searches({**config, "favorite_permits": []}, reference) == []
    assert handler.build_favorite_permit_weekend_searches({"favorite_permits": config["favorite_permits"]},
                                                         reference) == []


def test_scheduled_favorite_permits_alert_for_new_dates_and_preserve_latest_config(monkeypatch):
    config = {
        "_user_id": "123",
        "favorite_permits": [{"permit_id": "445856", "division_id": "8562"}],
        "favorite_permit_weekend_alerts": {"enabled": True},
    }
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(handler.recgov, "today", lambda: date(2026, 7, 2))
    monkeypatch.setattr(handler.recgov, "is_quiet_hours", lambda: False)
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_123.json"}]}
    s3.get_object.side_effect = lambda **_: {"Body": BytesIO(json.dumps(config).encode())}
    monkeypatch.setattr(handler.boto3, "client", Mock(return_value=s3))
    save = Mock(side_effect=lambda _, __, updated: config.update(updated) is None)
    monkeypatch.setattr(handler, "save_user_config", save)
    send = Mock(return_value={"ok": True})
    monkeypatch.setattr(handler, "send_telegram_notification", send)
    upstream = Mock()
    monkeypatch.setattr(handler.RecreationClient, "get_permit_availability", upstream)
    monkeypatch.setattr(handler.RecreationClient, "get_permit_content", lambda _: {
        "name": "Humboldt-Toiyabe", "divisions": {"8562": {"name": "Little Slide Canyon"}},
    })

    def check(quotas, alert_count):
        upstream.return_value = {"8562": quotas}
        response = handler.campsite_checker_handler({}, None)
        assert response["statusCode"] == 200
        summary = json.loads(response["body"])
        assert summary["total_searches"] == 1
        assert summary["notifications_sent"] == alert_count
        return config["favorite_permit_weekend_alerts"].get("last_availability_states", {})

    state = check({"2026-07-03": 2, "2026-07-04": 1, "2026-07-05": 3}, 1)
    assert state["445856"]["favorite_permit_dates"] == ["8562:2026-07-03"]
    assert check({"2026-07-03": 2}, 0) == state
    assert check({"2026-07-11": 2}, 1)["445856"]["favorite_permit_dates"] == ["8562:2026-07-11"]
    assert "A Friday or Saturday permit just opened" in send.call_args.args[2]
    assert save.call_count == 2

    latest = {**config, "favorite_permits": []}
    s3.get_object.side_effect = [
        {"Body": BytesIO(json.dumps(snapshot).encode())} for snapshot in (config, latest)
    ]
    assert check({}, 0)["445856"]["favorite_permit_dates"] == ["8562:2026-07-11"]
    assert save.call_count == 2
