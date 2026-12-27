import json
from datetime import date, datetime
from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

import campsite_handler
import permit_reminders
import recgov
import telegram_handler


@pytest.mark.parametrize(("now", "expected"), [
    ("2026-01-01T14:55:12+00:00", date(2026, 1, 1)),
    ("2026-07-01T13:55:43+00:00", date(2026, 7, 1)),
    ("2026-01-01T13:55:00+00:00", None),
    ("2026-07-01T13:54:59+00:00", None),
    ("2026-07-01T13:56:00+00:00", None),
    ("2026-07-01T14:55:00+00:00", None),
])
def test_scheduled_campbot_checks_permit_reminders_only_at_655_pacific(monkeypatch, now, expected):
    moment = datetime.fromisoformat(now).astimezone(recgov.PACIFIC)
    monkeypatch.setattr(recgov, "now", lambda: moment)
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    config = {"_user_id": "7", "permit_release_reminders": True}
    monkeypatch.setattr(campsite_handler, "get_all_user_configs",
                        lambda bucket, reminders_only=False: [config] if reminders_only else [])
    s3 = Mock()
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))
    send = Mock(return_value=1)
    monkeypatch.setattr(campsite_handler, "send_reminders", send)
    response = campsite_handler.lambda_handler({}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["notifications_sent"] == int(expected is not None)
    if expected is None:
        send.assert_not_called()
    else:
        assert send.call_args.args[:5] == (s3, "test-bucket", "7", config, expected)


def test_manual_check_at_655_does_not_send_reminders(monkeypatch):
    monkeypatch.setattr(recgov, "now", lambda: datetime(2026, 7, 1, 6, 55, tzinfo=recgov.PACIFIC))
    check = Mock()
    monkeypatch.setattr(campsite_handler, "check_permit_release_reminders", check)
    manual = Mock(return_value={"statusCode": 200})
    monkeypatch.setattr(campsite_handler, "handle_manual_check", manual)
    event = {"manual_check": True, "user_id": "7"}
    assert campsite_handler.lambda_handler(event, None) == {"statusCode": 200}
    manual.assert_called_once_with(event, None)
    check.assert_not_called()


def test_reminder_failure_does_not_break_scheduled_monitoring(monkeypatch, caplog):
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    config = {"_user_id": "7", "searches": [{"name": "Camping", "end_date": date.max.isoformat()}]}
    monkeypatch.setattr(campsite_handler, "get_all_user_configs", Mock(return_value=[config]))
    monkeypatch.setattr(campsite_handler, "check_permit_release_reminders", Mock(side_effect=RuntimeError))
    process = Mock(return_value=None)
    monkeypatch.setattr(campsite_handler, "process_search", process)
    response = campsite_handler.lambda_handler({}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["total_searches"] == 1
    process.assert_called_once_with(config["searches"][0])
    assert "Permit release reminder check failed: RuntimeError" in caplog.text


def test_matches_inclusive_dates_enabled_permits_and_favorites_only():
    watch = {"search_type": "permit", "permits": ["233262"], "start_date": "2026-07-15", "end_date": "2027-01-01"}
    config = {
        "favorite_permits": [
            {"id": "445857:44585703", "permit_id": "445857", "division_id": "44585703", "name": "Woods Creek"},
        ],
        "favorites": [{"id": "234567"}],
        "searches": [
            watch,
            {**watch, "permits": ["445856"], "enabled": False},
            {**watch, "permits": ["16"], "weekends_only": True},
            {**watch, "permits": ["11"], "start_date": "2027-01-02"},
            {**watch, "permits": ["12"], "start_date": "invalid"},
            {**watch, "permits": ["13"], "search_type": "campsite"},
            {**watch, "permits": [], "parks": ["14"], "end_date": "2026-07-15"},
        ],
        "archived_searches": [{**watch, "permits": ["15"]}],
    }
    rolling = {date(2026, 12, 31), date(2027, 1, 1)}
    assert permit_reminders.matching_releases(config, date(2026, 7, 1)) == {
        "233262": {"2-week walk-up": {date(2026, 7, 15)}},
        "16": {"6-month rolling": {date(2027, 1, 1)}},
        "445857": {"6-month rolling": {date(2027, 1, 1)}},
        "14": {"2-week walk-up": {date(2026, 7, 15)}},
    }


@pytest.mark.parametrize(("permit_id", "morning", "entry_date", "window"), [
    ("445859", "2027-07-08", "2027-07-15", "1-week release"),
    ("445859", "2027-07-01", "2027-07-15", None),
    ("445859", "2027-01-15", "2027-07-15", None),
    ("445856", "2027-07-12", "2027-07-15", "3-day release"),
    ("445856", "2027-07-01", "2027-07-15", None),
    ("445856", "2027-01-15", "2027-07-15", "6-month rolling"),
    ("445856", "2027-06-11", "2027-06-14", None),
    ("445857", "2027-01-15", "2027-07-15", "6-month rolling"),
    ("445857", "2027-07-01", "2027-07-15", None),
    ("233260", "2027-04-22", "2027-07-15", "Post-lottery release"),
    ("445860", "2027-04-22", "2027-07-15", "Post-lottery release"),
    ("445860", "2027-01-15", "2027-07-15", None),
    ("445860", "2027-04-22", "2027-04-30", None),
    ("233262", "2027-07-01", "2027-07-15", "2-week walk-up"),
    ("233262", "2027-01-15", "2027-07-15", "6-month rolling"),
    ("233262", "2027-04-16", "2027-04-30", None),
])
def test_permit_specific_windows(permit_id, morning, entry_date, window):
    config = {"searches": [{
        "search_type": "permit", "permits": [permit_id],
        "start_date": entry_date, "end_date": entry_date,
    }]}
    key = "445860" if permit_id == "233260" else permit_id
    expected = {key: {window: {date.fromisoformat(entry_date)}}} if window else {}
    assert permit_reminders.matching_releases(config, date.fromisoformat(morning)) == expected


def test_six_month_horizon_can_stall_or_advance_multiple_dates():
    config = {"favorite_permits": [
        {"id": "233262", "permit_id": "233262", "division_id": None, "name": "Inyo wilderness"},
    ]}
    assert permit_reminders.matching_releases(config, date(2026, 8, 29)) == {
        "233262": {"2-week walk-up": {date(2026, 9, 12)}},
    }
    config["searches"] = [{
        "search_type": "permit", "permits": ["233262"], "start_date": "2026-08-29", "end_date": "2026-09-01",
    }]
    assert permit_reminders.matching_releases(config, date(2026, 3, 1))["233262"]["6-month rolling"] == {
        date(2026, 8, 29), date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 1),
    }


def test_favorite_weekend_drops_default_on_and_can_be_disabled():
    config = {"favorite_permits": [
        {"id": "445859", "permit_id": "445859", "name": "Yosemite"},
    ]}
    assert permit_reminders.matching_releases(config, date(2027, 7, 9)) == {
        "445859": {"1-week release": {date(2027, 7, 16)}},
    }
    assert permit_reminders.matching_releases(config, date(2027, 7, 8)) == {}
    config["permit_reminder_weekend_drops"] = False
    assert permit_reminders.matching_releases(config, date(2027, 7, 9)) == {}


def test_target_date_matches_each_release_window_even_without_weekend_drops():
    config = {
        "permit_reminder_weekend_drops": False,
        "permit_target_reminders": [{"permit_id": "233262", "entry_date": "2027-07-15"}],
        "searches": [{
            "search_type": "permit", "permits": ["445859"], "start_date": "2027-06-04",
            "end_date": "2027-06-04", "weekends_only": True,
        }],
    }
    assert permit_reminders.matching_releases(config, date(2027, 1, 15)) == {
        "233262": {"6-month rolling": {date(2027, 7, 15)}},
    }
    assert permit_reminders.matching_releases(config, date(2027, 7, 1)) == {
        "233262": {"2-week walk-up": {date(2027, 7, 15)}},
    }
    assert permit_reminders.matching_releases(config, date(2027, 7, 2)) == {}
    assert permit_reminders.matching_releases(config, date(2027, 5, 28)) == {
        "445859": {"1-week release": {date(2027, 6, 4)}},
    }


def test_scheduled_check_prunes_expired_targets_when_reminders_are_off(monkeypatch):
    monkeypatch.setattr(recgov, "now", lambda: datetime(2027, 7, 1, 6, 55, tzinfo=recgov.PACIFIC))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    past = {"permit_id": "233262", "entry_date": "2027-06-30"}
    future = {"permit_id": "233262", "entry_date": "2027-07-15"}
    config = {"permit_target_reminders": [past, future], "permit_release_reminders": False}
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_7.json"}]}
    s3.get_object.side_effect = lambda **_: {"Body": BytesIO(json.dumps(config).encode())}
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))
    assert campsite_handler.check_permit_release_reminders("test-bucket") == 0
    s3.put_object.assert_called_once()
    assert json.loads(s3.put_object.call_args.kwargs["Body"]) == {
        **config, "permit_target_reminders": [future],
    }


def test_legacy_unpadded_telegram_dates_match_permit_releases():
    config = {"searches": [{
        "search_type": "permit", "permits": ["445859"],
        "start_date": "2027-6-5", "end_date": "2027-6-6",
    }]}
    assert permit_reminders.matching_releases(config, date(2027, 5, 29)) == {
        "445859": {"1-week release": {date(2027, 6, 5)}},
    }


def test_campbot_sends_once_per_permit_per_user_and_pacific_day(monkeypatch):
    config = {
        "favorite_permits": [
            {"id": "233262:495", "permit_id": "233262", "division_id": "495", "name": "Big Pine Creek"},
            {"id": "233262:512", "permit_id": "233262", "division_id": "512", "name": "North Fork"},
        ],
        "searches": [{"search_type": "permit", "permits": [233262], "start_date": "2026-11-01",
                      "end_date": "2026-11-01"}],
        "permit_release_reminders": True,
    }
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(recgov, "now", lambda: datetime(2026, 5, 1, 6, 55, tzinfo=recgov.PACIFIC))
    notify = Mock(return_value={"ok": True})
    monkeypatch.setattr(campsite_handler, "send_telegram_notification", notify)
    monkeypatch.setattr(campsite_handler, "process_search", Mock(return_value=None))
    archive = campsite_handler.archive_expired_searches
    monkeypatch.setattr(campsite_handler, "archive_expired_searches",
                        lambda config: archive(config, recgov.now().date()))
    configs = {
        "users/telegram_7.json": config,
        "users/telegram_8.json": {**config, "searches": []},
        "users/telegram_9.json": {**config, "notification_settings": {"telegram_enabled": False}},
        "users/telegram_10.json": {**config, "permit_release_reminders": False},
    }

    claimed = set()

    def put_object(*, Bucket, Key, Body, IfNoneMatch):
        assert Bucket == "test-bucket" and Body == b"" and IfNoneMatch == "*"
        if Key in claimed:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        claimed.add(Key)

    s3 = Mock(put_object=put_object)
    s3.list_objects_v2.return_value = {"Contents": [{"Key": key} for key in configs]}
    s3.get_object.side_effect = lambda *, Bucket, Key: {"Body": BytesIO(json.dumps(configs[Key]).encode())}
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))

    def notifications_sent():
        response = campsite_handler.lambda_handler({}, None)
        assert response["statusCode"] == 200
        return json.loads(response["body"])["notifications_sent"]

    assert notifications_sent() == 2
    assert notifications_sent() == 0
    assert claimed == {
        "users/permit-release-reminders/2026-05-01/7/233262",
        "users/permit-release-reminders/2026-05-01/8/233262",
    }
    assert [call.args[:2] for call in notify.call_args_list] == [("test-token", "7"), ("test-token", "8")]
    assert notify.call_args.kwargs == {"parse_mode": None}
    text = notify.call_args_list[0].args[2]
    assert "6-month rolling: 2026-10-31, 2026-11-01" in text
    assert "2-week walk-up: 2026-05-15" in text
    assert text.splitlines()[-1] == "Book: https://www.recreation.gov/permits/233262"

    monkeypatch.setattr(recgov, "now", lambda: datetime(2026, 5, 2, 6, 55, tzinfo=recgov.PACIFIC))
    assert notifications_sent() == 2


def test_plain_reminder_delivery_does_not_retry_on_ambiguous_failure(monkeypatch):
    request = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(campsite_handler.urllib.request, "urlopen", request)
    assert campsite_handler.send_telegram_notification("test-token", "7", "Reminder", parse_mode=None) is None
    request.assert_called_once()


def test_reminders_command_saves_opt_in_without_editing_favorites(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "7")
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "secret")
    favorites = [{"id": "233262:495", "permit_id": "233262", "division_id": "495", "name": "Big Pine Creek"}]
    config = {"searches": [], "favorite_permits": favorites}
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
    assert config["permit_release_reminders"] is True
    assert config["favorite_permits"] == favorites
    assert "*on*" in notify.call_args.args[1]
    command("/reminders off")
    assert config == {"searches": [], "permit_release_reminders": False, "favorite_permits": favorites}
    save.assert_called_with("test-bucket", 7, config)
