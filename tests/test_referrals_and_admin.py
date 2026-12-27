import io
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import boto3
import pytest
from botocore.stub import ANY, Stubber

import access_control
import campsite_handler
import mini_app
import telegram_handler
from telegram_handler import load_user_config as s3_load_user_config
from tests.test_mini_app import NOW, TOKEN, signed_data


ADMIN = {"id": 123, "first_name": "Owner"}
FRIEND = {"id": 124, "first_name": "Riley", "username": "riley_trails"}
SECOND = {"id": 125, "first_name": "Morgan"}
BUCKET = "test-bucket"
WEBHOOK_SECRET = "test-webhook-secret"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", " 123, invalid ")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("CONFIG_BUCKET", BUCKET)
    monkeypatch.setenv("MINI_APP_URL", "https://example.test/campbot")
    monkeypatch.setattr(mini_app.time, "time", lambda: NOW)
    state = {"users": {}, "invites": {}, "invites_enabled": True}
    configs = {}

    def load_state(bucket):
        assert bucket == BUCKET
        return deepcopy(state)

    def save_state(bucket, updated):
        assert bucket == BUCKET
        state.update(deepcopy(updated))

    def load_config(bucket, user_id):
        assert bucket == BUCKET
        return deepcopy(configs.get(user_id, {"searches": []}))

    def save_config(bucket, user_id, config):
        assert bucket == BUCKET
        configs[user_id] = deepcopy(config)
        return True

    def request(action, data=None, *, user=ADMIN):
        response = mini_app.handle_mini_app_request({
            "httpMethod": "GET" if data is None else "POST",
            "queryStringParameters": {"action": action},
            "headers": {"X-Telegram-Init-Data": signed_data(user=json.dumps(user))},
            "body": json.dumps(data),
        }, TOKEN, BUCKET, load_config, telegram_handler.save_user_config, get_bot_username_fn=lambda _: "campbot_test_bot",
            get_all_configs_fn=lambda _: [{**config, "user_id": uid} for uid, config in configs.items()])
        return response["statusCode"], json.loads(response["body"])

    def webhook(command, user=FRIEND, *, chat_id=None):
        event = {
            "headers": {"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET},
            "body": json.dumps({"message": {
                "from": user, "chat": {"id": user["id"] if chat_id is None else chat_id}, "text": command,
            }}),
        }
        return telegram_handler.lambda_handler(event, None)["statusCode"]

    for name, function in (("load_access_state", load_state), ("save_access_state", save_state)):
        monkeypatch.setattr(access_control, name, function)
    for name, function in (("load_user_config", load_config), ("save_user_config", save_config)):
        monkeypatch.setattr(telegram_handler, name, function)
    send, menu = Mock(), Mock()
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", send)
    monkeypatch.setattr(telegram_handler, "set_chat_menu_button", menu)
    return request, webhook, send, menu, state, configs


def create_invite(request, user=ADMIN):
    status, invite = request("invite", {}, user=user)
    assert status == 201
    return invite["code"], invite


def test_dynamic_allowlist_reads_state_only_for_non_admin(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "junk, 123 ")
    load = Mock(return_value={"users": {"124": FRIEND}})
    assert access_control.is_user_allowed(BUCKET, 123, load_state_fn=load)
    load.assert_not_called()
    assert access_control.is_user_allowed(BUCKET, 124, load_state_fn=load)
    assert not access_control.is_user_allowed(BUCKET, 125, load_state_fn=load)
    load.side_effect = OSError
    assert not access_control.is_user_allowed(BUCKET, 124, load_state_fn=load)
    load.reset_mock()
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "invalid")
    assert not access_control.is_user_allowed(BUCKET, 124, load_state_fn=load)
    load.assert_not_called()


def test_single_use_referral_and_signup_ping(app, monkeypatch):
    request, webhook, send, menu, state, _ = app
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123, 190")
    assert request("searches", user=FRIEND)[0] == 403
    code, invite = create_invite(request)
    assert invite["deep_link"] == f"https://t.me/campbot_test_bot?start=ref_{code}"
    assert invite["deep_link"] in invite["onboarding_text"]
    assert "https://telegram.org" in invite["onboarding_text"]
    assert f"/start ref_{code}" in invite["onboarding_text"]
    assert invite["created_at"]

    assert webhook(f"/start ref_{code}", chat_id=-100) == 200
    send.assert_not_called()
    assert state["invites"][code]["used_by"] is None

    def send_with_admin_failure(chat_id, *args, **kwargs):
        if chat_id == 190:
            raise OSError

    send.side_effect = send_with_admin_failure
    assert webhook(f"/start@campbot_test_bot ref_{code}") == 200
    welcome, *signup = send.call_args_list
    assert welcome.args[0] == FRIEND["id"]
    assert "Welcome to Campbot" in welcome.args[1]
    assert welcome.args[3] == {"inline_keyboard": [[{
        "text": "🏕️ Open Campbot", "web_app": {"url": "https://example.test/campbot"},
    }]]}
    menu.assert_called_once_with(FRIEND["id"], TOKEN, "https://example.test/campbot")
    assert {call.args[0] for call in signup} == {123, 190}
    assert all("Riley (invited by Owner)" in call.args[1] for call in signup)
    assert state["invites"][code]["used_by"] == FRIEND["id"]
    status, payload = request("searches", user=FRIEND)
    assert status == 200 and payload["is_admin"] is False
    assert payload["limits"] == {"max_searches": 5, "max_favorites": 10}
    assert request("invite", {}, user=FRIEND)[0] == 201
    for user in (FRIEND, SECOND):
        assert webhook(f"/start ref_{code}", user) == 200
        assert send.call_args.args[:2] == (user["id"], access_control.INVALID_INVITE)
    assert str(SECOND["id"]) not in state["users"]


def test_invite_pause_and_resume(app):
    request, webhook, send, _, state, _ = app
    code, _ = create_invite(request)
    assert request("admin_invites", {"enabled": False})[1]["invites_enabled"] is False
    assert request("invite", {}) == (403, {"error": access_control.INVITES_PAUSED})
    assert webhook(f"/start ref_{code}") == 200
    assert send.call_args.args[1] == access_control.INVITES_PAUSED
    assert state["invites"][code]["used_by"] is None
    assert not state["users"]
    assert request("admin_invites", {"enabled": "true"})[0] == 400
    assert request("admin_invites", {"enabled": True})[1]["invites_enabled"] is True
    assert webhook(f"/start ref_{code}") == 200
    assert str(FRIEND["id"]) in state["users"]


def test_admin_summary_and_revoke(app, monkeypatch):
    request, webhook, _, _, state, configs = app
    assert request("admin") == (200, {
        "user_count": 1, "active_searches": 0, "total_searches": 0, "pending_invites": 0,
        "invites_enabled": True, "users": [{
            "id": 123, "name": "Owner", "username": None, "is_admin": True, "invited_by": None,
            "invited_by_name": None, "joined_at": None, "active_searches": 0, "total_searches": 0,
        }],
    })
    code, _ = create_invite(request)
    assert webhook(f"/start ref_{code}") == 200
    assert request("admin", user=FRIEND)[0] == 403
    assert request("admin_invites", {"enabled": False}, user=FRIEND)[0] == 403
    assert request("admin_revoke", {"user_id": 125}, user=FRIEND)[0] == 403
    second_code, _ = create_invite(request, FRIEND)
    assert webhook(f"/start ref_{second_code}", SECOND) == 200
    create_invite(request, SECOND)
    configs[123] = {"searches": [{"name": "Owner search"}]}
    configs[124] = {"searches": [{"enabled": True}, {"enabled": False}], "permit_release_reminders": True,
                    "favorite_weekend_alerts": {"enabled": True}, "favorite_permit_weekend_alerts": {"enabled": True}}
    _, summary = request("admin")
    assert (summary["user_count"], summary["active_searches"], summary["total_searches"],
            summary["pending_invites"]) == (3, 2, 3, 1)
    users = {user["id"]: user for user in summary["users"]}
    assert users[124]["username"] == FRIEND["username"] and users[124]["invited_by_name"] == "Owner"
    assert users[125]["invited_by"] == 124 and users[125]["invited_by_name"] == "Riley"
    assert request("admin_revoke", {"user_id": 123}) == (400, {"error": "Cannot revoke an admin."})
    assert request("admin_revoke", {"user_id": True})[0] == 400
    assert request("admin_revoke", {"user_id": 999})[0] == 400
    with monkeypatch.context() as patch:
        patch.setattr(telegram_handler, "save_user_config", lambda *_: False)
        assert request("admin_revoke", {"user_id": 124})[0] == 502
        assert "124" in state["users"]
    status, summary = request("admin_revoke", {"user_id": 124})
    assert status == 200 and summary["user_count"] == 2 and summary["active_searches"] == 1
    assert request("searches", user=FRIEND)[0] == 403
    assert configs[124]["searches"] == [{"enabled": False}, {"enabled": False}]
    assert all(configs[124][key]["enabled"] is False for key in (
        "favorite_weekend_alerts", "favorite_permit_weekend_alerts",
    ))
    assert configs[124]["permit_release_reminders"] is False


def test_revoke_invalidates_only_unused_invites_from_removed_member(app):
    request, webhook, send, _, state, _ = app
    friend_code, _ = create_invite(request)
    assert webhook(f"/start ref_{friend_code}") == 200
    used, _ = create_invite(request, FRIEND)
    assert webhook(f"/start ref_{used}", SECOND) == 200
    unused, _ = create_invite(request, FRIEND)
    stale_invite = deepcopy(state["invites"][unused])
    other, _ = create_invite(request, SECOND)

    status, summary = request("admin_revoke", {"user_id": FRIEND["id"]})
    assert status == 200 and summary["pending_invites"] == 1
    assert unused not in state["invites"]
    assert state["invites"][used]["used_by"] == SECOND["id"]
    assert state["invites"][other]["used_by"] is None

    for restore_stale_invite in (False, True):
        if restore_stale_invite:
            state["invites"][unused] = stale_invite
        stranger = {"id": 126}
        assert webhook(f"/start ref_{unused}", stranger) == 200
        assert send.call_args.args[:2] == (stranger["id"], access_control.INVALID_INVITE)
        assert "126" not in state["users"]


def test_invite_from_removed_admin_is_not_redeemable(app, monkeypatch):
    request, webhook, send, _, state, _ = app
    code, _ = create_invite(request)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "190")
    assert webhook(f"/start ref_{code}") == 200
    assert send.call_args.args[:2] == (FRIEND["id"], access_control.INVALID_INVITE)
    assert state["invites"][code]["used_by"] is None


@pytest.mark.parametrize("reminders_only", [False, True])
def test_scheduled_checker_skips_revoked_configs_until_reinvite(app, monkeypatch, reminders_only):
    request, webhook, _, _, state, _ = app
    code, _ = create_invite(request)
    assert webhook(f"/start ref_{code}") == 200
    assert request("admin_revoke", {"user_id": FRIEND["id"]})[0] == 200
    assert str(FRIEND["id"]) in state["revoked_users"]

    client = Mock()
    client.list_objects_v2.return_value = {"Contents": [
        {"Key": f"users/telegram_{user['id']}.json"} for user in (ADMIN, FRIEND)
    ]}
    client.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(state).encode())}
    monkeypatch.setattr(campsite_handler.boto3, "client", lambda _: client)
    config = Mock(side_effect=lambda *_: {"searches": [{"enabled": True}], "permit_release_reminders": True})
    monkeypatch.setattr(campsite_handler, "load_user_config", config)

    def loaded_ids():
        return [item["_user_id"] for item in campsite_handler.get_all_user_configs(
            BUCKET, reminders_only=reminders_only,
        )]

    assert loaded_ids() == [str(ADMIN["id"])]
    client.get_object.assert_called_once_with(Bucket=BUCKET, Key=access_control.ACCESS_KEY)
    config.assert_called_once_with(BUCKET, str(ADMIN["id"]))

    code, _ = create_invite(request)
    assert webhook(f"/start ref_{code}") == 200
    assert str(FRIEND["id"]) not in state["revoked_users"]
    assert loaded_ids() == [str(ADMIN["id"]), str(FRIEND["id"])]

    client.get_object.side_effect = OSError("unavailable")
    assert loaded_ids() == [str(ADMIN["id"]), str(FRIEND["id"])]


@pytest.mark.parametrize("reminders_only", [False, True])
def test_scheduled_checker_does_not_skip_revoked_id_promoted_to_admin(monkeypatch, reminders_only):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", " 123 , , +124, invalid")
    client = Mock()
    client.list_objects_v2.return_value = {"Contents": [
        {"Key": f"users/telegram_{user['id']}.json"} for user in (ADMIN, FRIEND)
    ]}
    revoked_users = {str(user["id"]): True for user in (ADMIN, FRIEND)}
    client.get_object.return_value = {"Body": io.BytesIO(json.dumps({"revoked_users": revoked_users}).encode())}
    monkeypatch.setattr(campsite_handler.boto3, "client", lambda _: client)
    config = Mock(return_value={"searches": [{"enabled": True}], "permit_release_reminders": True})
    monkeypatch.setattr(campsite_handler, "load_user_config", config)

    assert [item["_user_id"] for item in campsite_handler.get_all_user_configs(
        BUCKET, reminders_only=reminders_only,
    )] == [str(ADMIN["id"])]
    config.assert_called_once_with(BUCKET, str(ADMIN["id"]))


def test_search_cap_shared_between_telegram_and_mini_app(app):
    request, webhook, send, _, _, configs = app
    start, end = (datetime.now(timezone.utc).date() + timedelta(days=n) for n in (1, 3))
    data = {"park_id": "232447", "start_date": start.isoformat(), "end_date": end.isoformat()}
    for i in range(4):
        assert request("searches", {**data, "name": f"Search {i}"})[0] == 201
    assert webhook(f'/add "Telegram Search" {start} {end} 232447', ADMIN) == 200
    assert len(configs[123]["searches"]) == 5
    assert request("searches", {**data, "name": "Too many"})[0] == 400
    for command, park in (("add", "232447"), ("addpermit", "445856")):
        assert webhook(f'/{command} "Too many" {start} {end} {park}', ADMIN) == 200
        assert "up to 5 searches" in send.call_args.args[1]
    assert len(configs[123]["searches"]) == 5


def test_combined_favorite_cap_covers_batch_adds_and_allows_replacements(app):
    request, _, _, _, _, configs = app
    parks = [{"id": str(232440 + i), "name": f"Park {i}"} for i in range(9)]
    assert request("favorites", {"action": "add_many", "parks": parks})[0] == 200
    permit = {"permit_id": "445856", "name": "A permit"}
    other = {"permit_id": "445857", "name": "Another permit"}
    assert request("favorite_permits", {"action": "add_many", "permits": [permit, other]})[0] == 400
    assert "favorite_permits" not in configs[123]
    assert request("favorite_permits", {"action": "add", "permit": permit})[0] == 200
    assert request("favorite_permits", {"action": "add", "permit": other})[0] == 400
    park = {"id": "232449", "name": "Another park"}
    for action, items in (("add", {"park": park}), ("add_many", {"parks": [park]})):
        status, error = request("favorites", {"action": action, **items})
        assert status == 400 and "up to 10 favorites" in error["error"]
    assert request("favorites", {"action": "remove", "park_id": parks[0]["id"]})[0] == 200
    assert request("favorite_permits", {"action": "add", "permit": other})[0] == 200


def test_s3_conditional_write_retries_against_latest_invite_state(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(ADMIN["id"]))
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="test",
                          aws_secret_access_key="test")
    monkeypatch.setattr(access_control.boto3, "client", lambda _: client)
    params = {"Bucket": BUCKET, "Key": access_control.ACCESS_KEY}
    writes = {**params, "Body": ANY, "ContentType": "application/json"}
    with Stubber(client) as s3:
        s3.add_client_error("get_object", service_error_code="NoSuchKey", expected_params=params)
        s3.add_response("put_object", {}, {**writes, "IfNoneMatch": "*"})
        issued = access_control.create_invite(BUCKET, ADMIN)

        def read_invite(invite, etag):
            state = {"invites_enabled": True, "users": {}, "invites": {invite["code"]: invite}}
            s3.add_response("get_object", {"ETag": etag, "Body": io.BytesIO(json.dumps(state).encode())}, params)

        read_invite(issued, '"original"')
        s3.add_client_error("put_object", service_error_code="PreconditionFailed",
                            expected_params={**writes, "IfMatch": '"original"'})
        read_invite({**issued, "used_by": SECOND["id"]}, '"redeemed"')
        with pytest.raises(access_control.InviteError, match="already been used"):
            access_control.redeem_invite(BUCKET, issued["code"], FRIEND)
        s3.assert_no_pending_responses()


@pytest.mark.parametrize("existing", [False, True])
def test_referral_initializes_config_without_bucket_wide_list(app, monkeypatch, existing):
    request, webhook, send, _, _, _ = app
    code, _ = create_invite(request)
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    monkeypatch.setattr(telegram_handler, "load_user_config", s3_load_user_config)
    monkeypatch.setattr(telegram_handler.boto3, "client", lambda _: client)
    key = {"Bucket": BUCKET, "Key": f"users/telegram_{FRIEND['id']}.json"}
    default = telegram_handler.default_user_config(FRIEND["id"])
    write = {**key, "IfNoneMatch": "*", "ContentType": "application/json", "Body": json.dumps(default).encode()}
    with Stubber(client) as s3:
        s3.add_client_error("get_object", service_error_code="AccessDenied", expected_params=key)
        if existing:
            s3.add_client_error("put_object", service_error_code="PreconditionFailed", expected_params=write)
            config = {**default, "searches": [{"name": "Existing trip"}]}
            s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(config).encode())}, key)
        else:
            s3.add_response("put_object", {}, write)
        assert webhook(f"/start ref_{code}") == 200
        assert "Welcome to Campbot" in send.call_args_list[0].args[1]
        assert default["user_id"] == str(FRIEND["id"])
        assert default["searches"] == default["archived_searches"] == []
        s3.assert_no_pending_responses()


@pytest.mark.parametrize(("error_code", "status"), [("PreconditionFailed", 412), ("412", 412)])
def test_missing_config_initialization_preserves_concurrent_save(monkeypatch, error_code, status):
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    monkeypatch.setattr(telegram_handler.boto3, "client", lambda _: client)
    key = {"Bucket": BUCKET, "Key": f"users/telegram_{FRIEND['id']}.json"}
    default = telegram_handler.default_user_config(FRIEND["id"])
    saved = {**default, "searches": [{"name": "Trip created concurrently"}]}
    with Stubber(client) as s3:
        s3.add_client_error("get_object", service_error_code="NoSuchKey", expected_params=key)
        s3.add_client_error("put_object", service_error_code=error_code, http_status_code=status, expected_params={
            **key, "Body": json.dumps(default).encode(), "ContentType": "application/json", "IfNoneMatch": "*",
        })
        s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(saved).encode())}, key)
        assert s3_load_user_config(BUCKET, FRIEND["id"]) == saved
        s3.assert_no_pending_responses()
