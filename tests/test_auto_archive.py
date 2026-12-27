import json
from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

import campsite_handler as checker
import telegram_handler as telegram


@pytest.mark.parametrize(
    ("search", "expired"),
    [
        ({"end_date": "2025-07-02"}, False),
        ({"end_date": "2025-07-01"}, False),
        ({"end_date": "2025-06-30"}, True),
        ({}, False),
        ({"end_date": "2025-06-31"}, False),
        ({"end_date": None}, False),
        ({"end_date": 20250701}, False),
    ],
)
@pytest.mark.parametrize("reference_date", [date(2025, 7, 1), datetime(2025, 7, 1, 23, 59)])
def test_is_search_expired(search, expired, reference_date):
    assert checker.is_search_expired(search, reference_date) is expired


def test_archive_expired_searches_keeps_history_and_active_order():
    active = {"name": "Future", "end_date": "2025-07-02"}
    invalid = {"name": "Invalid", "end_date": "invalid", "enabled": True}
    past = {"name": "Past", "end_date": "2025-06-30", "enabled": True}
    past_disabled = {"name": "Past disabled", "end_date": "2025-06-29", "enabled": False}
    today = {"name": "Today", "end_date": "2025-07-01", "enabled": True}
    previous = {"name": "Previous", "archived_at": "2025-06-28T18:30:00"}
    config = {"searches": [past, active, today, past_disabled, invalid], "archived_searches": [previous]}

    assert checker.archive_expired_searches(config, date(2025, 7, 1)) == [past, past_disabled]
    assert config["searches"] == [active, today, invalid]
    assert today["enabled"] is True
    assert "archived_at" not in today
    assert config["archived_searches"] == [previous, past, past_disabled]
    assert previous["archived_at"] == "2025-06-28T18:30:00"
    for search in (past, past_disabled):
        assert search["enabled"] is False
        datetime.fromisoformat(search["archived_at"])
    assert checker.archive_expired_searches(config, date(2025, 7, 1)) == []
    assert config["archived_searches"] == [previous, past, past_disabled]


@pytest.mark.parametrize("config", [{}, {"searches": []}, {"searches": [{"end_date": "2025-07-02"}]}])
def test_archive_expired_searches_does_not_mutate_when_nothing_expires(config):
    original_searches = config.get("searches")
    assert checker.archive_expired_searches(config, date(2025, 7, 1)) == []
    assert "archived_searches" not in config
    assert config.get("searches") is original_searches


@pytest.fixture
def runtime(monkeypatch):
    today = date.today()
    expired = {
        "name": "Expired <trip> & friends",
        "parks": ["111111"],
        "start_date": (today - timedelta(days=3)).isoformat(),
        "end_date": (today - timedelta(days=1)).isoformat(),
        "enabled": True,
    }
    active = {
        "name": "Upcoming trip",
        "parks": ["222222"],
        "start_date": (today + timedelta(days=1)).isoformat(),
        "end_date": (today + timedelta(days=3)).isoformat(),
        "enabled": True,
        "last_availability_state": {"has_sites": False},
    }
    config = {"searches": [expired, active], "version": "1.0"}
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_42.json"}]}
    s3.get_object.side_effect = lambda **kwargs: {"Body": BytesIO(json.dumps(config).encode())}
    monkeypatch.setenv("CONFIG_BUCKET", "config-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(checker.boto3, "client", Mock(return_value=s3))
    park = Mock(return_value=(None, None, {}, "Park"))
    monkeypatch.setattr(checker, "check_park", park)
    monkeypatch.setattr(checker, "generate_human_output", Mock(return_value=("", False)))
    send = Mock(return_value={"ok": True})
    monkeypatch.setattr(checker, "send_telegram_notification", send)
    return config, s3, park, send


def assert_config_archived(config, s3, *, checked=False):
    s3.put_object.assert_called_once()
    write = s3.put_object.call_args.kwargs
    assert write["Bucket"] == "config-bucket"
    assert write["Key"] == "users/telegram_42.json"
    saved = json.loads(write["Body"])
    expired, *remaining = config["searches"]
    if checked:
        remaining = [dict(search, last_availability_state={
            **search["last_availability_state"], "site_count": 0,
            "last_checked": saved["searches"][index]["last_availability_state"]["last_checked"],
        }) for index, search in enumerate(remaining)]
        datetime.fromisoformat(remaining[0]["last_availability_state"]["last_checked"])
    assert saved["searches"] == remaining
    assert "_user_id" not in saved
    assert saved["version"] == config["version"]
    archived, = saved["archived_searches"]
    assert archived["name"] == expired["name"]
    assert archived["enabled"] is False
    datetime.fromisoformat(archived["archived_at"])


def test_scheduled_handler_skips_expired_searches_and_notifies_after_saving(runtime):
    config, s3, park, send = runtime

    def check_park(*args, **kwargs):
        s3.put_object.assert_not_called()
        return None, None, {}, "Park"

    park.side_effect = check_park

    response = checker.campsite_checker_handler({}, None)

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["archived_searches"] == 1
    assert body["total_searches"] == 1
    assert body["notifications_sent"] == 1
    assert body["results"][0]["search_name"] == "Upcoming trip"
    assert "error" not in body["results"][0]
    assert_config_archived(config, s3, checked=True)
    park.assert_called_once()
    assert park.call_args.args[0] == "222222"
    send.assert_called_once()
    token, chat_id, text = send.call_args.args
    assert (token, chat_id) == ("test-token", "42")
    assert "Auto-archived" in text
    assert "Expired &lt;trip&gt; &amp; friends" in text
    expired = config["searches"][0]
    assert f"{expired['start_date']} to {expired['end_date']}" in text


def test_scheduled_handler_saves_archive_and_changed_mixed_state_together(runtime, monkeypatch):
    config, s3, park, send = runtime
    config["notification_settings"] = {"telegram_enabled": False}
    config["searches"][1]["last_availability_state"] = {"has_sites": True, "site_count": 1}
    monkeypatch.setattr(checker, "generate_human_output", Mock(return_value=(
        "🏕 Park: 1 site(s) available; 1 mixed-site plan(s) available", True
    )))

    response = checker.campsite_checker_handler({}, None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["archived_searches"] == 1
    park.assert_called_once()
    assert s3.get_object.call_count == 3
    s3.put_object.assert_called_once()
    saved = json.loads(s3.put_object.call_args.kwargs["Body"])
    active, = saved["searches"]
    assert active["last_availability_state"]["has_mixed_site_plans"] is True
    assert active["last_availability_state"]["site_count"] == 1
    archived, = saved["archived_searches"]
    assert archived["name"] == config["searches"][0]["name"]
    send.assert_not_called()


@pytest.mark.parametrize("reason", ["disabled", "no token", "delivery failed", "save failed"])
def test_scheduled_handler_continues_without_archive_notification(runtime, monkeypatch, reason):
    config, s3, park, send = runtime
    if reason == "disabled":
        config["notification_settings"] = {"telegram_enabled": False}
    elif reason == "no token":
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    elif reason == "delivery failed":
        send.return_value = None
    else:
        s3.put_object.side_effect = RuntimeError("S3 unavailable")

    response = checker.campsite_checker_handler({}, None)

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["archived_searches"] == (0 if reason == "save failed" else 1)
    assert body["notifications_sent"] == 0
    park.assert_called_once()
    assert park.call_args.args[0] == "222222"
    if reason == "delivery failed":
        send.assert_called_once()
    else:
        send.assert_not_called()


def test_scheduled_handler_reports_zero_archives_without_users(runtime):
    _, s3, park, send = runtime
    s3.list_objects_v2.return_value = {}
    response = checker.campsite_checker_handler({}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["archived_searches"] == 0
    s3.put_object.assert_not_called()
    park.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize("has_active", [True, False])
def test_manual_handler_archives_before_checking(runtime, has_active):
    config, s3, park, send = runtime
    if not has_active:
        config["searches"].pop()

    def check_park(*args, **kwargs):
        assert_config_archived(config, s3)
        send.assert_called_once()
        return None, None, {}, "Park"

    park.side_effect = check_park
    response = checker.handle_manual_check(
        {"user_id": "42", "telegram_chat_id": 123, "telegram_bot_token": "manual-token"}, None
    )

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["total_searches"] == int(has_active)
    assert body["errors"] == 0
    assert_config_archived(config, s3)
    assert send.call_count == 2
    token, chat_id, text = send.call_args_list[0].args
    assert (token, chat_id) == ("manual-token", 123)
    assert "Auto-archived" in text
    assert "Expired &lt;trip&gt; &amp; friends" in text
    if has_active:
        park.assert_called_once()
        assert park.call_args.args[0] == "222222"
    else:
        park.assert_not_called()
        assert "No enabled searches remain" in send.call_args.args[2]


def test_manual_archive_uses_latest_settings_not_check_payload(runtime):
    config, s3, park, _ = runtime
    config["settings"] = {"theme": "light", "notifications": {"api_alerts": False}}
    submitted = {**config, "settings": {"theme": "dark"}}
    response = checker.handle_manual_check({"user_id": "42", "user_config": submitted}, None)
    assert response["statusCode"] == 200
    park.assert_called_once()
    assert_config_archived(config, s3)
    assert json.loads(s3.put_object.call_args.kwargs["Body"])["settings"] == config["settings"]


def test_manual_handler_continues_if_archives_cannot_be_saved(runtime):
    _, s3, park, send = runtime
    s3.put_object.side_effect = RuntimeError("S3 unavailable")

    response = checker.handle_manual_check(
        {"user_id": "42", "telegram_chat_id": 123, "telegram_bot_token": "manual-token"}, None
    )

    assert response["statusCode"] == 200
    park.assert_called_once()
    assert park.call_args.args[0] == "222222"
    assert "Couldn't save" in send.call_args_list[0].args[2]


@pytest.mark.parametrize(
    ("config", "expected_text"),
    [
        ({"searches": []}, "don't have any archived searches"),
        ({"archived_searches": []}, "don't have any archived searches"),
        (None, "Error loading your configuration"),
    ],
)
def test_archived_command_empty_and_load_error(monkeypatch, config, expected_text):
    load = Mock(return_value=config)
    send = Mock()
    monkeypatch.setattr(telegram, "load_user_config", load)
    monkeypatch.setattr(telegram, "send_telegram_notification", send)

    telegram.handle_archived_command(123, "test-token", "config-bucket", 42)

    load.assert_called_once_with("config-bucket", 42)
    assert expected_text in send.call_args.args[1]


def test_new_telegram_user_config_has_empty_archive(monkeypatch):
    s3 = Mock()
    s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    monkeypatch.setattr(telegram.boto3, "client", Mock(return_value=s3))

    config = telegram.load_user_config("config-bucket", 42)

    s3.put_object.assert_called_once()
    assert s3.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    assert json.loads(s3.put_object.call_args.kwargs["Body"]) == config
    assert config["searches"] == []
    assert config["archived_searches"] == []


def test_archived_command_lists_search_details_as_plain_text(monkeypatch):
    searches = [
        {
            "name": "Yosemite_[trip]*",
            "start_date": "2025-06-23",
            "end_date": "2025-06-27",
            "parks": ["111111", 222222],
            "archived_at": "2025-06-27T18:30:00",
        },
        {"name": "Older trip", "start_date": "2025-06-17", "end_date": "2025-06-18", "parks": ["333333"]},
    ]
    monkeypatch.setattr(telegram, "load_user_config", Mock(return_value={"archived_searches": searches}))
    send = Mock()
    monkeypatch.setattr(telegram, "send_telegram_notification", send)

    telegram.handle_archived_command(123, "test-token", "config-bucket", 42)

    send.assert_called_once()
    chat_id, text, token = send.call_args.args
    assert (chat_id, token) == (123, "test-token")
    assert send.call_args.kwargs == {"parse_mode": None}
    assert "Yosemite_[trip]*" in text
    assert "2025-06-23 to 2025-06-27" in text
    assert "Parks: 111111, 222222" in text
    assert "Archived on: 2025-06-27" in text
    assert "T18:30:00" not in text
    assert "Older trip" in text
    assert "Parks: 333333" in text
    assert text.count("Archived on:") == 1


def test_archived_command_truncates_whole_entries_and_counts_remaining(monkeypatch):
    searches = [
        {"name": f"Trip {i}", "start_date": "2025-06-23", "end_date": "2025-06-27", "parks": ["111111"]}
        for i in range(100)
    ]
    monkeypatch.setattr(telegram, "load_user_config", Mock(return_value={"archived_searches": searches}))
    send = Mock()
    monkeypatch.setattr(telegram, "send_telegram_notification", send)

    telegram.handle_archived_command(123, "test-token", "config-bucket", 42)

    send.assert_called_once()
    text = send.call_args.args[1]
    shown = text.count("Parks: 111111")
    assert 0 < shown < len(searches)
    assert len(text) <= 4000
    assert text.endswith(f"\n\n... and {len(searches) - shown} more archived search(es)")


def telegram_event(command):
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
        "body": json.dumps({"message": {"chat": {"id": 123}, "from": {"id": 42}, "text": command}}),
    }


@pytest.fixture
def telegram_auth(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "42")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret")


def test_telegram_handler_routes_archived_command(monkeypatch, telegram_auth):
    monkeypatch.setenv("CONFIG_BUCKET", "config-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    archived = Mock()
    monkeypatch.setattr(telegram, "handle_archived_command", archived)

    assert telegram.telegram_bot_handler(telegram_event("/archived"), None)["statusCode"] == 200
    archived.assert_called_once_with(123, "test-token", "config-bucket", 42)


@pytest.mark.parametrize("command", ["/start", "/help", "/unknown"])
def test_telegram_help_lists_archived_command(monkeypatch, telegram_auth, command):
    monkeypatch.setenv("CONFIG_BUCKET", "config-bucket")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    send = Mock()
    monkeypatch.setattr(telegram, "send_telegram_notification", send)

    assert telegram.telegram_bot_handler(telegram_event(command), None)["statusCode"] == 200
    assert "`/archived` - Show your archived searches" in send.call_args.args[1]
