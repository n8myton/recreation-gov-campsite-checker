import json
import logging
from datetime import datetime
from io import BytesIO
from unittest.mock import Mock

import pytest
import requests

import campsite_handler
import telegram_handler
from clients.recreation_client import DEFAULT_TIMEOUT, RecreationClient


@pytest.fixture(autouse=True)
def lambda_environment(monkeypatch):
    monkeypatch.setenv("CONFIG_BUCKET", "test-bucket")
    monkeypatch.delenv("RECREATION_HTTP_TIMEOUT", raising=False)
    RecreationClient.clear_cache()
    yield
    RecreationClient.clear_cache()


def response(payload, status=200):
    return Mock(status_code=status, text="upstream error", json=Mock(return_value=payload))


def test_recreation_session_and_cache_reset_between_invocations(monkeypatch):
    session = RecreationClient._session
    assert isinstance(session, requests.Session)
    get = Mock(side_effect=[
        response({"campsites": {}}),
        response({"campground": {"facility_name": "First name"}}),
        response({"campsites": {"new": {}}}),
        response({"campground": {"facility_name": "Second name"}}),
        response({"campsites": {}}),
    ])
    monkeypatch.setattr(session, "get", get)
    list_configs = Mock(return_value=[])
    monkeypatch.setattr(campsite_handler, "get_all_user_configs", list_configs)
    month = datetime(2026, 5, 1)

    assert RecreationClient.get_availability("1", month) == {"campsites": {}}
    assert RecreationClient.get_availability("1", month) == {"campsites": {}}
    assert RecreationClient.get_park_name("1") == "First name"
    assert RecreationClient.get_park_name("1") == "First name"
    assert get.call_count == 2
    assert all(call.kwargs["timeout"] == DEFAULT_TIMEOUT for call in get.call_args_list)

    assert campsite_handler.lambda_handler({}, None)["statusCode"] == 200
    list_configs.assert_called_once_with("test-bucket")
    monkeypatch.setenv("RECREATION_HTTP_TIMEOUT", "2.5")
    assert RecreationClient.get_availability("1", month) == {"campsites": {"new": {}}}
    assert RecreationClient.get_park_name("1") == "Second name"
    assert RecreationClient.get_availability("1", datetime(2026, 6, 1)) == {"campsites": {}}
    assert RecreationClient._session is session
    assert get.call_count == 5
    assert all(call.kwargs["timeout"] == 2.5 for call in get.call_args_list[2:])


def test_failed_recreation_responses_are_not_cached(monkeypatch):
    get = Mock(side_effect=[
        response({}, status=503),
        response({"campsites": {}}),
        response({"campground": {}}),
        response({"campground": {"facility_name": "Park"}}),
    ])
    monkeypatch.setattr(RecreationClient._session, "get", get)
    monkeypatch.setenv("RECREATION_HTTP_TIMEOUT", "nan")
    month = datetime(2026, 5, 1)

    with pytest.raises(RuntimeError, match="503"):
        RecreationClient.get_availability("1", month)
    assert RecreationClient.get_availability("1", month) == {"campsites": {}}
    with pytest.raises(KeyError, match="facility_name"):
        RecreationClient.get_park_name("1")
    assert RecreationClient.get_park_name("1") == "Park"
    assert all(call.kwargs["timeout"] == DEFAULT_TIMEOUT for call in get.call_args_list)


def search_state(site_count):
    return {"has_sites": bool(site_count), "site_count": site_count, "last_checked": "previous"}


def check_result(search, site_count):
    if site_count is None:
        return {"search_name": search["name"], "error": "503", "has_availabilities": False}
    return {
        "search_name": search["name"],
        "camping_output": f"🏕 Park: {site_count} sites available",
        "has_availabilities": bool(site_count),
    }


@pytest.mark.parametrize(("previous", "current", "expected_puts"), [
    ((1, 4), (2, 0), 1),
    ((1, 0), (1, 0), 1),
    ((1, 0), (None, 0), 1),
    ((1, 0), (None, None), 0),
])
def test_scheduled_state_writes_are_batched(monkeypatch, previous, current, expected_puts):
    config = {
        "searches": [
            {"name": str(index), "last_availability_state": search_state(count)}
            for index, count in enumerate(previous)
        ],
        "notification_settings": {"telegram_enabled": False},
    }
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_1.json"}]}
    s3.get_object.side_effect = lambda **_: {"Body": BytesIO(json.dumps(config).encode())}
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))
    process = Mock(side_effect=lambda search: check_result(search, current[int(search["name"])]))
    monkeypatch.setattr(campsite_handler, "process_search", process)

    result = campsite_handler.lambda_handler({}, None)

    assert result["statusCode"] == 200
    assert json.loads(result["body"])["total_searches"] == 2
    assert s3.get_object.call_count == 2 + expected_puts
    revocations, *config_reads = s3.get_object.call_args_list
    assert revocations.kwargs == {"Bucket": "test-bucket", "Key": "access/state.json"}
    assert all(
        call.kwargs == {"Bucket": "test-bucket", "Key": "users/telegram_1.json"}
        for call in config_reads
    )
    assert s3.put_object.call_count == expected_puts
    if expected_puts:
        saved = s3.put_object.call_args.kwargs
        assert saved["Key"] == "users/telegram_1.json"
        saved_config = json.loads(saved["Body"])
        assert "_user_id" not in saved_config
        for index, search in enumerate(saved_config["searches"]):
            state = search["last_availability_state"]
            if current[index] is None:
                assert state == search_state(previous[index])
            else:
                assert state["site_count"] == current[index]
                assert datetime.fromisoformat(state["last_checked"])


@pytest.mark.parametrize("config_deleted", [False, True])
def test_scheduled_state_merge_preserves_concurrent_edits(monkeypatch, config_deleted):
    class NoSuchKey(Exception):
        pass

    initial = {
        "searches": [
            {"name": "deleted search", "last_availability_state": search_state(1)},
            {"name": "kept search", "last_availability_state": search_state(1)},
        ],
        "notification_settings": {"telegram_enabled": False},
    }
    edited = {
        "searches": [
            {"name": "new search", "enabled": True},
            {"name": "kept search", "enabled": False},
        ],
        "notification_settings": {"telegram_enabled": True},
    }
    stored_config = initial

    def get_object(**kwargs):
        if stored_config is None:
            raise NoSuchKey
        return {"Body": BytesIO(json.dumps(stored_config).encode())}

    def process(search):
        nonlocal stored_config
        stored_config = None if config_deleted else edited
        return check_result(search, 2)

    s3 = Mock()
    s3.exceptions.NoSuchKey = NoSuchKey
    s3.list_objects_v2.return_value = {"Contents": [{"Key": "users/telegram_1.json"}]}
    s3.get_object.side_effect = get_object
    monkeypatch.setattr(campsite_handler.boto3, "client", Mock(return_value=s3))
    monkeypatch.setattr(campsite_handler, "process_search", process)

    result = campsite_handler.lambda_handler({}, None)

    assert result["statusCode"] == 200
    assert s3.get_object.call_count == 3
    if config_deleted:
        s3.put_object.assert_not_called()
    else:
        assert s3.put_object.call_count == 1
        saved = json.loads(s3.put_object.call_args.kwargs["Body"])
        updated_state = saved["searches"][1].pop("last_availability_state")
        assert updated_state["site_count"] == 2
        assert saved == edited


@pytest.mark.parametrize(("use_payload", "config", "status"), [
    (True, {"searches": [{"name": "trip"}]}, 200),
    (False, {"searches": [{"name": "trip"}]}, 200),
    (True, {}, 404),
])
def test_manual_check_reads_s3_only_without_payload(monkeypatch, use_payload, config, status):
    load = Mock(return_value=config)
    send = Mock()
    monkeypatch.setattr(campsite_handler, "load_user_config", load)
    monkeypatch.setattr(campsite_handler, "send_telegram_notification", send)
    monkeypatch.setattr(campsite_handler, "process_search", lambda search: check_result(search, 0))
    event = {
        "manual_check": True,
        "user_id": "42",
        "telegram_chat_id": 42,
        "telegram_bot_token": "test-token",
    }
    if use_payload:
        event["user_config"] = config

    result = campsite_handler.lambda_handler(event, None)

    assert result["statusCode"] == status
    if use_payload:
        load.assert_not_called()
    else:
        load.assert_called_once_with("test-bucket", "42")
    send.assert_called_once()
    if status == 200:
        assert "Manual Check Complete" in send.call_args.args[2]


def test_telegram_check_passes_config_without_logging_token(monkeypatch, caplog, capsys):
    token = "test-telegram-token-do-not-log"
    config = {"searches": [{"name": "trip"}]}
    load = Mock(return_value=config)
    invoke = Mock(return_value={"StatusCode": 200, "Payload": BytesIO(b"{}")})
    send = Mock()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "42")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(telegram_handler, "load_user_config", load)
    monkeypatch.setattr(telegram_handler.boto3, "client", Mock(return_value=Mock(invoke=invoke)))
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", send)
    body = {"message": {"text": "/check", "chat": {"id": 42}, "from": {"id": 42}}}
    headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
    with caplog.at_level(logging.DEBUG, logger=telegram_handler.__name__):
        result = telegram_handler.lambda_handler({"body": json.dumps(body), "headers": headers}, None)

    assert result == {"statusCode": 200, "body": "OK"}
    load.assert_called_once_with("test-bucket", 42)
    send.assert_called_once()
    assert invoke.call_args.kwargs["FunctionName"] == "campbot"
    assert json.loads(invoke.call_args.kwargs["Payload"])["user_config"] == config
    assert "Invoking campbot Lambda" in caplog.text
    captured = capsys.readouterr()
    assert token not in caplog.text + captured.out + captured.err
