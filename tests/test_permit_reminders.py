import json
from datetime import date, datetime
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

import permit_reminders
import telegram_handler


def scheduled_event(timestamp):
    return {
        "source": "aws.events",
        "detail-type": "Scheduled Event",
        "resources": ["arn:aws:events:us-west-1:123456789012:rule/campbot-permit-release-reminders"],
        "time": timestamp,
    }


@pytest.mark.parametrize(("scheduled", "now", "expected"), [
    ("2026-01-01T14:55:00Z", "2026-01-01T14:55:12+00:00", date(2026, 1, 1)),
    ("2026-07-01T13:55:00Z", "2026-07-01T13:55:43+00:00", date(2026, 7, 1)),
    ("2026-01-01T13:55:00Z", "2026-01-01T13:55:00+00:00", None),
    ("2026-07-01T14:55:00Z", "2026-07-01T14:55:00+00:00", None),
    ("2026-07-01T13:55:00Z", "2026-07-01T14:00:00+00:00", None),
    ("2026-07-01T13:55:00Z", "2026-07-02T13:55:00+00:00", None),
    ("invalid", "2026-07-01T13:55:00+00:00", None),
])
def test_pacific_schedule_guard(scheduled, now, expected):
    assert permit_reminders.reminder_day(scheduled_event(scheduled), datetime.fromisoformat(now)) == expected


def test_matches_inclusive_dates_enabled_permits_and_favorites_only():
    watch = {"search_type": "permit", "permits": ["233262"], "start_date": "2026-07-15", "end_date": "2027-01-01"}
    config = {
        "favorite_permits": ["445857", "invalid"],
        "favorites": [{"id": "234567"}],
        "searches": [
            watch,
            {**watch, "permits": ["445856"], "enabled": False},
            {**watch, "permits": ["233260"], "weekends_only": True},
            {**watch, "permits": ["11"], "start_date": "2027-01-02"},
            {**watch, "permits": ["12"], "start_date": "invalid"},
            {**watch, "permits": ["13"], "search_type": "campsite"},
            {**watch, "permits": [], "parks": ["14"], "end_date": "2026-07-15"},
        ],
        "archived_searches": [{**watch, "permits": ["15"]}],
    }
    rolling = {date(2026, 12, 31), date(2027, 1, 1)}
    assert permit_reminders.matching_releases(config, date(2026, 7, 1)) == {
        "233262": {"6-month rolling": rolling, "2-week walk-up": {date(2026, 7, 15)}},
        "233260": {"6-month rolling": {date(2027, 1, 1)}},
        "445857": {"6-month rolling": rolling, "2-week walk-up": {date(2026, 7, 15)}},
        "14": {"2-week walk-up": {date(2026, 7, 15)}},
    }


def test_six_month_horizon_can_stall_or_advance_multiple_dates():
    config = {"favorite_permits": ["233262"]}
    assert permit_reminders.matching_releases(config, date(2026, 8, 29)) == {
        "233262": {"2-week walk-up": {date(2026, 9, 12)}},
    }
    assert permit_reminders.matching_releases(config, date(2026, 3, 1))["233262"]["6-month rolling"] == {
        date(2026, 8, 29), date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 1),
    }


def test_schedule_sends_once_per_permit_per_user_and_pacific_day(monkeypatch):
    config = {
        "favorite_permits": ["233262"],
        "searches": [{"search_type": "permit", "permits": [233262], "start_date": "2026-07-01",
                      "end_date": "2026-07-01"}],
        "permit_release_reminders": True,
    }
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "7, 8, 9, invalid")
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(telegram_handler, "reminder_day", lambda event: date(2026, 1, 1))
    load = Mock(side_effect=lambda bucket, user, **kwargs: config if user != "9" else {
        **config, "notification_settings": {"telegram_enabled": False},
    })
    monkeypatch.setattr(telegram_handler, "load_user_config", load)
    notify = Mock(return_value={"ok": True})
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", notify)

    claimed = set()

    def put_object(*, Bucket, Key, Body, IfNoneMatch):
        assert Bucket == "test-bucket" and Body == b"" and IfNoneMatch == "*"
        if Key in claimed:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        claimed.add(Key)

    s3 = Mock(put_object=put_object)
    monkeypatch.setattr(telegram_handler.boto3, "client", Mock(return_value=s3))
    event = scheduled_event("2026-01-01T14:55:00Z")
    assert telegram_handler.lambda_handler({"body": json.dumps(event)}, None)["statusCode"] == 403
    assert telegram_handler.lambda_handler(event, None) == {"notifications_sent": 2}
    assert telegram_handler.lambda_handler(event, None) == {"notifications_sent": 0}
    assert claimed == {
        "users/permit-release-reminders/2026-01-01/7/233262",
        "users/permit-release-reminders/2026-01-01/8/233262",
    }
    load.assert_any_call("test-bucket", "7", create_if_missing=False)
    assert [call.args[0] for call in notify.call_args_list] == ["7", "8"]
    text = notify.call_args.args[1]
    assert "6-month rolling: 2026-07-01" in text
    assert "2-week walk-up: 2026-01-15" in text
    assert "https://www.recreation.gov/permits/233262/registration" in text

    monkeypatch.setattr(telegram_handler, "reminder_day", lambda event: date(2026, 1, 2))
    assert telegram_handler.lambda_handler(scheduled_event("2026-01-02T14:55:00Z"), None) == {
        "notifications_sent": 2,
    }


def test_reminders_command_saves_opt_in_and_favorites_in_private_chat(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "7")
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "secret")
    config = {"searches": []}
    monkeypatch.setattr(telegram_handler, "load_user_config", Mock(return_value=config))
    save = Mock(return_value=True)
    monkeypatch.setattr(telegram_handler, "save_user_config", save)
    notify = Mock()
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", notify)

    def command(text, chat_id=7):
        assert telegram_handler.lambda_handler({
            "headers": {"X-Telegram-Bot-Api-Secret-Token": "secret"},
            "body": json.dumps({"message": {"text": text, "from": {"id": 7}, "chat": {"id": chat_id}}}),
        }, None) == {"statusCode": 200, "body": "OK"}

    command("/reminders")
    assert "*off*" in notify.call_args.args[1]
    command("/reminders on", chat_id=-10)
    save.assert_not_called()
    command("/reminders@campbot on")
    command("/reminders favorite https://www.recreation.gov/permits/233262/registration")
    command("/reminders favorite 233262")
    assert config["permit_release_reminders"] is True
    assert config["favorite_permits"] == ["233262"]
    assert "*on*" in notify.call_args.args[1]
    command("/reminders unfavorite 233262")
    command("/reminders off")
    assert config == {"searches": [], "permit_release_reminders": False, "favorite_permits": []}
    save.assert_called_with("test-bucket", 7, config)
