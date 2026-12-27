"""Telegram admin IDs and S3-backed referral access."""

import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from urllib.request import urlopen

import boto3
from botocore.exceptions import ClientError


MAX_SEARCHES_PER_USER = 5
MAX_FAVORITES_PER_USER = 10
ACCESS_KEY = "access/state.json"
INVITES_PAUSED = "Invites are currently paused."
INVALID_INVITE = "This invite link is invalid or has already been used."
LOG = logging.getLogger(__name__)
_bot_usernames = {}


class InviteError(ValueError):
    pass


class AccessConflict(RuntimeError):
    pass


class AccessState(dict):
    def __init__(self, state, etag):
        super().__init__(state)
        self.etag = etag


def parse_admin_ids():
    return {
        value for raw in os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
        if re.fullmatch(r"[0-9]+", value := raw.strip())
    }


def is_admin(user_id):
    return str(user_id) in parse_admin_ids()


def load_access_state(bucket_name):
    s3 = boto3.client("s3")
    try:
        response = s3.get_object(Bucket=bucket_name, Key=ACCESS_KEY)
    except s3.exceptions.NoSuchKey:
        return AccessState({"invites_enabled": True, "users": {}, "invites": {}}, None)
    except s3.exceptions.ClientError as error:
        # With prefix-scoped ListBucket, S3 can return AccessDenied for a missing key.
        if error.response["Error"]["Code"] != "AccessDenied" or any(
            item["Key"] == ACCESS_KEY for page in s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket_name, Prefix=ACCESS_KEY
            ) for item in page.get("Contents", [])
        ):
            raise
        return AccessState({"invites_enabled": True, "users": {}, "invites": {}}, None)
    return AccessState(json.loads(response["Body"].read()), response["ETag"])


def save_access_state(bucket_name, state):
    condition = {"IfMatch": state.etag} if state.etag is not None else {"IfNoneMatch": "*"}
    try:
        boto3.client("s3").put_object(
            Bucket=bucket_name, Key=ACCESS_KEY, Body=json.dumps(state).encode(),
            ContentType="application/json", **condition,
        )
    except ClientError as error:
        if error.response["Error"]["Code"] in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise AccessConflict("Access changed. Try again.") from error
        raise


def is_user_allowed(bucket_name, user_id, *, load_state_fn=load_access_state):
    admin_ids = parse_admin_ids()
    if not admin_ids or type(user_id) is not int:
        return False
    if str(user_id) in admin_ids:
        return True
    try:
        return str(user_id) in load_state_fn(bucket_name)["users"]
    except Exception as error:
        LOG.warning("Could not check Telegram access: %s", type(error).__name__)
        return False


def display_name(user):
    return (" ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
            or user.get("username") or f"Telegram user {user['id']}")


def _change_state(bucket_name, load_state_fn, save_state_fn, change):
    for attempt in range(3):
        state = load_state_fn(bucket_name)
        result = change(state)
        try:
            if save_state_fn(bucket_name, state) is False:
                raise RuntimeError("Couldn't save Telegram access.")
        except AccessConflict:
            if attempt == 2:
                raise
        else:
            return result


def create_invite(bucket_name, creator_user, *, load_state_fn=load_access_state, save_state_fn=save_access_state):
    def change(state):
        if not state.get("invites_enabled", True):
            raise InviteError(INVITES_PAUSED)
        if not is_admin(creator_user["id"]) and str(creator_user["id"]) not in state["users"]:
            raise InviteError("Unauthorized Telegram user")
        invites = state["invites"]
        code = secrets.token_urlsafe(9)
        while code in invites:
            code = secrets.token_urlsafe(9)
        invite = {
            "code": code, "created_by": creator_user["id"], "created_by_name": display_name(creator_user),
            "created_at": datetime.now(timezone.utc).isoformat(), "used_by": None,
            "used_by_name": None, "used_at": None,
        }
        invites[code] = invite
        return invite

    return _change_state(bucket_name, load_state_fn, save_state_fn, change)


def redeem_invite(bucket_name, code, telegram_user, *, load_state_fn=load_access_state,
                  save_state_fn=save_access_state):
    def change(state):
        if not state.get("invites_enabled", True):
            raise InviteError(INVITES_PAUSED)
        invite = state["invites"].get(code)
        user_id = telegram_user["id"]
        if not invite or invite["used_by"] is not None or str(user_id) in state["users"] or is_admin(user_id):
            raise InviteError(INVALID_INVITE)
        creator_id = invite["created_by"]
        if not is_admin(creator_id) and str(creator_id) not in state["users"]:
            raise InviteError(INVALID_INVITE)
        now = datetime.now(timezone.utc).isoformat()
        user = {
            "id": user_id, "username": telegram_user.get("username"), "first_name": telegram_user.get("first_name"),
            "last_name": telegram_user.get("last_name"), "invited_by": invite["created_by"],
            "invited_by_name": invite["created_by_name"], "invite_code": code, "joined_at": now,
        }
        invite.update(used_by=user_id, used_by_name=display_name(user), used_at=now)
        state["users"][str(user_id)] = user
        state.get("revoked_users", {}).pop(str(user_id), None)
        return user, invite

    return _change_state(bucket_name, load_state_fn, save_state_fn, change)


def revoke_user(bucket_name, target_user_id, *, load_state_fn=load_access_state, save_state_fn=save_access_state,
                load_config_fn=None, save_config_fn=None):
    if is_admin(target_user_id):
        raise ValueError("Cannot revoke an admin.")

    def change(state):
        user_key = str(target_user_id)
        if user_key not in state["users"]:
            raise ValueError("User not found.")
        if load_config_fn is not None and save_config_fn is not None:
            config = load_config_fn(bucket_name, target_user_id)
            if config is None:
                raise RuntimeError("Couldn't load the user's configuration.")
            updated = {
                **config, "searches": [{**search, "enabled": False} for search in config.get("searches", [])],
                "permit_release_reminders": False,
            }
            for key in ("favorite_weekend_alerts", "favorite_permit_weekend_alerts"):
                updated[key] = {**config.get(key, {}), "enabled": False}
            if not save_config_fn(bucket_name, target_user_id, updated):
                raise RuntimeError("Couldn't disable the user's alerts.")
        del state["users"][user_key]
        state.setdefault("revoked_users", {})[user_key] = True
        state["invites"] = {
            code: invite for code, invite in state["invites"].items()
            if str(invite["created_by"]) != user_key or invite["used_by"] is not None
        }

    _change_state(bucket_name, load_state_fn, save_state_fn, change)


def set_invites_enabled(bucket_name, enabled, *, load_state_fn=load_access_state, save_state_fn=save_access_state):
    def change(state):
        state["invites_enabled"] = enabled

    _change_state(bucket_name, load_state_fn, save_state_fn, change)


def build_onboarding_text(bot_username, code):
    deep_link = f"https://t.me/{bot_username}?start=ref_{code}"
    return deep_link, (
        "You're invited to Campbot!\n\n"
        "1. Install Telegram if you don't already have it: https://telegram.org\n"
        f"2. Open this single-use invite in Telegram and tap Start: {deep_link}\n"
        f"3. If the link doesn't start the bot, open @{bot_username} and send /start ref_{code}."
    )


def get_bot_username(bot_token):
    configured = os.environ.get("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    if configured:
        return configured
    if bot_token not in _bot_usernames:
        try:
            with urlopen(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=3) as response:
                username = json.load(response)["result"]["username"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            LOG.warning("Could not look up Telegram bot username: %s", type(error).__name__)
            return "Campbot"
        _bot_usernames[bot_token] = username
    return _bot_usernames[bot_token]
