#!/usr/bin/env python3
"""
Telegram Bot Handler for Campsite Checker
Handles user interactions and manages per-user campsite search configurations.
"""

import hmac
import json
import logging
import urllib.request
import urllib.parse
import os
import boto3
from datetime import datetime, timedelta
import re
import recgov
import access_control
from botocore.exceptions import ClientError
from mini_app import handle_mini_app_request, mini_app_route, parse_permit_input

LOG = logging.getLogger(__name__)

# Load environment variables when running locally
try:
    from dotenv import load_dotenv
    if os.path.exists('.env'):
        load_dotenv()
except ImportError:
    pass

def send_telegram_notification(chat_id, text, bot_token, reply_markup=None, *, parse_mode="Markdown"):
    """Send a message via Telegram Bot API"""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    
    data = {
        "chat_id": chat_id,
        "text": text
    }
    if parse_mode:
        data["parse_mode"] = parse_mode
    
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    
    data_encoded = urllib.parse.urlencode(data).encode()
    
    req = urllib.request.Request(url, data=data_encoded)
    with urllib.request.urlopen(req) as response:
        result = response.read().decode()
    
    return json.loads(result)

def default_user_config(user_id):
    return {
        "version": "1.0",
        "user_id": str(user_id),
        "notification_settings": {
            "telegram_enabled": True,
            "pushover_enabled": False,
            "only_notify_on_availability": True,
            "include_search_name_in_notification": True
        },
        "searches": [],
        "archived_searches": []
    }


def load_user_config(bucket_name, user_id):
    """Load or initialize a user-specific search configuration in S3."""
    s3 = boto3.client('s3')
    config_key = f"users/telegram_{user_id}.json"
    key = {"Bucket": bucket_name, "Key": config_key}

    try:
        try:
            response = s3.get_object(**key)
        except s3.exceptions.NoSuchKey:
            config = default_user_config(user_id)
            return config if save_user_config(bucket_name, user_id, config) else None
        except ClientError as error:
            if error.response["Error"]["Code"] != "AccessDenied":
                raise
            # A missing object can look like AccessDenied with prefix-scoped ListBucket.
            config = default_user_config(user_id)
            try:
                s3.put_object(
                    **key, Body=json.dumps(config).encode(), ContentType="application/json", IfNoneMatch="*",
                )
            except ClientError as write_error:
                if write_error.response["Error"]["Code"] != "PreconditionFailed":
                    raise
                response = s3.get_object(**key)
            else:
                return config
        config_content = response['Body'].read().decode('utf-8')
        return json.loads(config_content)
    except Exception as e:
        LOG.error("Error loading user config for %s: %s", user_id, e)
        return None

def save_user_config(bucket_name, user_id, config):
    """Save user-specific search configuration to S3"""
    s3 = boto3.client('s3')
    config_key = f"users/telegram_{user_id}.json"
    
    try:
        config_content = json.dumps(config, indent=2)
        s3.put_object(
            Bucket=bucket_name,
            Key=config_key,
            Body=config_content.encode('utf-8'),
            ContentType='application/json'
        )
        return True
    except Exception as e:
        LOG.error("Error saving user config for %s: %s", user_id, e)
        return False

def get_all_user_configs(bucket_name):
    """Get all user configurations for scheduled monitoring"""
    s3 = boto3.client('s3')
    user_configs = []

    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket_name, Prefix="users/telegram_"):
        for obj in page.get("Contents", []):
            if re.fullmatch(r"users/telegram_[0-9]+\.json", obj['Key']):
                user_id = obj['Key'].replace('users/telegram_', '').replace('.json', '')
                config = load_user_config(bucket_name, user_id)
                if config is None:
                    raise RuntimeError("Couldn't load a user configuration.")
                user_configs.append({**config, "user_id": user_id})
    return user_configs

def parse_park_input(park_input):
    """Parse park input - accepts only park ID numbers or recreation.gov URLs"""
    # If it's a direct ID (all digits)
    if park_input.isdigit():
        return park_input
    
    # If it's a recreation.gov URL
    url_match = re.search(r'recreation\.gov/camping/campgrounds/(\d+)', park_input)
    if url_match:
        return url_match.group(1)
    
    # Park names are not supported - only numeric IDs and URLs
    return None

def get_mini_app_url(event):
    url = os.environ.get('MINI_APP_URL')
    if url:
        return url
    request_context = event.get('requestContext') or {}
    headers = {key.lower(): value for key, value in (event.get('headers') or {}).items()}
    host = request_context.get('domainName') or headers.get('host') or ''
    if not re.fullmatch(r'[A-Za-z0-9.-]+(?::[0-9]+)?', host):
        return None
    stage = request_context.get('stage')
    return f"https://{host}/{urllib.parse.quote(stage, safe='')}" if stage and stage != '$default' else f"https://{host}/"


def set_chat_menu_button(chat_id, bot_token, mini_app_url):
    data = {
        "chat_id": chat_id,
        "menu_button": json.dumps({
            "type": "web_app",
            "text": "Search Manager",
            "web_app": {"url": mini_app_url},
        }),
    }
    url = f"https://api.telegram.org/bot{bot_token}/setChatMenuButton"
    try:
        with urllib.request.urlopen(url, data=urllib.parse.urlencode(data).encode(), timeout=3):
            pass
    except (OSError, ValueError):
        pass


def mini_app_keyboard(mini_app_url):
    return {"inline_keyboard": [[{
        "text": "🏕️ Open Search Manager", "web_app": {"url": mini_app_url},
    }]]} if mini_app_url else None


def handle_start_command(chat_id, bot_token, mini_app_url=None):
    """Handle /start command"""
    welcome_message = """🏕️ *Welcome to Campsite Bot!*

I'll help you monitor recreation.gov campsites and wilderness permits and notify you when availability opens up.

*Available Commands:*
• `/add` - Add a new campsite search
• `/addpermit` - Add a wilderness permit search
• `/reminders` - Manage 6:55 a.m. Pacific permit release reminders
• `/list` - Show your active searches
• `/archived` - Show your archived searches
• `/toggle <name>` - Enable/disable a search
• `/delete <name>` - Remove a search
• `/deleteall` - Remove all searches (reset)
• `/check` - Manually check all your searches
• `/help` - Show this help message

*Getting Started:*
1. Use `/add` or `/addpermit` to create your first search
2. I'll check every few minutes, pausing 11pm-6am Pacific
3. You'll get notified here when availability is found!

*Example:* `/addpermit "Wilderness Trip" 2027-07-04 2027-07-06 445859`"""

    if mini_app_url:
        welcome_message = welcome_message.replace(
            "*Available Commands:*", "*Available Commands:*\n• `/app` - Open the Search Manager"
        ).replace(
            "Use `/add` or `/addpermit` to create your first search",
            "Tap *Open Search Manager* below to create a campsite search, or use `/addpermit` for permits",
        )
        return send_telegram_notification(chat_id, welcome_message, bot_token, mini_app_keyboard(mini_app_url))
    return send_telegram_notification(chat_id, welcome_message, bot_token)

def handle_add_command(chat_id, message_text, bot_token, bucket_name, user_id, permit_command=False):
    """Handle /add command with guided search creation"""
    command = "addpermit" if permit_command else "add"
    permit_help = '📝 *Add a Wilderness Permit Search*\n\nFormat: `/addpermit "Search Name" YYYY-MM-DD YYYY-MM-DD permit_id [division_id ...]`'
    quoted_pattern = rf'/{command}(?:@\w+)?\s+["“”]([^"“”]+)["“”]\s+(\S+)\s+(\S+)\s+(.+)'
    match = re.match(quoted_pattern, message_text)
    
    if match:
        search_name = match.group(1)
        start_date = match.group(2)
        end_date = match.group(3)
        park_input = match.group(4)
        
        # Clean up search name - strip any remaining quotes that might have been captured
        # Handle both straight quotes (") and curly quotes (" ")
        search_name = search_name.strip('"').strip('\u201c').strip('\u201d')
    else:
        # Smarter fallback parsing without quotes - look for date patterns
        parts = message_text.split()
        if len(parts) < 4:
            help_message = """📝 *Add New Search*

Format: `/add "Search Name" start_date end_date park_id`

*Examples:*
• `/add "Yosemite Trip" 2025-07-04 2025-07-06 232448`
• `/add "Christmas Camping" 2025-10-15 2025-10-17 232472`
• `/add "Grand Canyon Camping" 2025-08-01 2025-08-03 232266`

*Finding Park IDs:*
• Visit recreation.gov and search for your campground
• When you view campsites, check the URL - it will contain the park ID
• Example: `recreation.gov/camping/campgrounds/232448` → Park ID is `232448`
"""
            
            return send_telegram_notification(chat_id, permit_help if permit_command else help_message, bot_token)
        
        # Look for date patterns to identify where search name ends
        date_pattern = r'\d{4}-\d{2}-\d{2}'
        search_name = None
        start_date = None
        end_date = None
        park_input = None
        
        # Find the first date in the parts
        date_start_index = None
        for i, part in enumerate(parts[1:], 1):  # Skip '/add'
            if re.match(date_pattern, part):
                date_start_index = i
                break
        
        if date_start_index is None or date_start_index + 1 >= len(parts):
            # No date found or not enough parts after first date
            help_message = """❌ *Invalid Format*

I couldn't find valid dates in your command. 

*Format:* `/add "Search Name" start_date end_date park_id`

*Examples:*
• `/add "Yosemite Trip" 2025-07-04 2025-07-06 232448`
• `/add Jtree 2025-07-04 2025-07-06 232472`

*Park ID required - find it in the recreation.gov campground URL*"""
            
            return send_telegram_notification(chat_id, permit_help if permit_command else help_message, bot_token)
        
        # Check if we have a second date
        if date_start_index + 1 < len(parts) and re.match(date_pattern, parts[date_start_index + 1]):
            # We have both dates
            search_name = ' '.join(parts[1:date_start_index])
            start_date = parts[date_start_index]
            end_date = parts[date_start_index + 1]
            if date_start_index + 2 < len(parts):
                park_input = ' '.join(parts[date_start_index + 2:])
            else:
                park_input = None
        else:
            # Only one date found - malformed
            help_message = """❌ *Invalid Format*

I found only one date. Please provide both start and end dates.

*Format:* `/add "Search Name" start_date end_date park_id`

*Examples:*
• `/add "Yosemite Trip" 2025-07-04 2025-07-06 232448`
• `/add Jtree 2025-07-04 2025-07-06 232472`"""
            
            return send_telegram_notification(chat_id, permit_help if permit_command else help_message, bot_token)
        
        # Validate we have all required parts
        if not search_name or not search_name.strip():
            help_message = """❌ *Missing Search Name*

Please provide a name for your search.

*Format:* `/add "Search Name" start_date end_date park_id`"""
            
            return send_telegram_notification(chat_id, permit_help if permit_command else help_message, bot_token)
            
        if not park_input or not park_input.strip():
            help_message = """❌ *Missing Park Information*

Please provide the park ID number.

*Format:* `/add "Search Name" start_date end_date park_id`

*Examples:*
• `/add "Yosemite Trip" 2025-07-04 2025-07-06 232448`
• `/add "Joshua Tree" 2025-10-15 2025-10-17 232472`

*Find Park IDs:* Visit recreation.gov, search for your campground, and copy the ID from the URL."""
            
            return send_telegram_notification(chat_id, permit_help if permit_command else help_message, bot_token)
        
        search_name = search_name.strip()
        park_input = park_input.strip()
        
        # Clean up search name - strip any quotes that might have been included
        # Handle both straight quotes (") and curly quotes (" ")
        search_name = search_name.strip('"').strip('\u201c').strip('\u201d')
        
    try:
        resource_input, *division_ids = park_input.strip().split()
        permit_id = parse_permit_input(resource_input)
        is_permit = permit_command or (permit_id is not None and not resource_input.isdigit())
        if is_permit and (not permit_id or any(not re.fullmatch(r'[0-9]+', div) for div in division_ids)):
            return send_telegram_notification(
                chat_id, "❌ Use a numeric permit ID or recreation.gov permit URL and numeric division IDs.", bot_token
            )

        # Validate dates
        try:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d')
            end_dt = datetime.strptime(end_date, '%Y-%m-%d')
            if is_permit and start_dt > end_dt:
                raise ValueError("End date must be on or after start date")
            if not is_permit and start_dt >= end_dt:
                raise ValueError("End date must be after start date")
            # Allow dates that are today or in the future (give some flexibility)
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            if start_dt < today:
                raise ValueError("Start date must be today or in the future")
        except ValueError as e:
            return send_telegram_notification(chat_id, f"❌ Invalid date: {str(e)}", bot_token)
        
        # Parse park
        park_id = None if is_permit else parse_park_input(park_input)
        if not is_permit and not park_id:
            return send_telegram_notification(
                chat_id, 
                f"❌ Invalid park ID '{park_input}'. Please use a numeric park ID from recreation.gov URLs (e.g., 232448).",
                bot_token
            )
        
        # Load user config
        config = load_user_config(bucket_name, user_id)
        if not config:
            return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
        if len(config.get("searches", [])) >= access_control.MAX_SEARCHES_PER_USER:
            return send_telegram_notification(
                chat_id, f"You can save up to {access_control.MAX_SEARCHES_PER_USER} searches. Delete one to add another.",
                bot_token,
            )
        
        # Create new search
        new_search = {
            "name": search_name,
            "enabled": True,
            "start_date": start_date,
            "end_date": end_date,
            "weekends_only": False,
            "priority": "normal",
            "created_at": datetime.now().isoformat(),
            "last_availability_state": None  # Initialize state tracking for smart notifications
        }
        if is_permit:
            new_search.update(search_type="permit", permits=[permit_id], division_ids=division_ids, group_size=1)
        else:
            new_search.update(parks=[park_id], campsite_type=None, campsite_ids=[], nights=(end_dt - start_dt).days)
        
        # Check for duplicate names (case-insensitive)
        existing_names = [s["name"].lower() for s in config["searches"]]
        if search_name.lower() in existing_names:
            return send_telegram_notification(
                chat_id,
                f"❌ You already have a search named '{search_name}'. Use a different name or delete the existing one first.",
                bot_token
            )
        
        # Add search and save
        config["searches"].append(new_search)
        
        if save_user_config(bucket_name, user_id, config):
            resource = f"🏔️ *Permit:* {permit_id}" if is_permit else f"🏕️ *Park:* {park_id}"
            availability = "permits" if is_permit else "sites"
            success_message = f"""✅ *Added "{search_name}"!*

📅 *Dates:* {start_date} to {end_date}
{resource}
🔔 *Status:* Enabled

I'll check this search every few minutes (paused 11pm-6am Pacific) and notify you when {availability} become available! 🎉

Use `/list` to see all your searches."""
            
            return send_telegram_notification(chat_id, success_message, bot_token)
        else:
            return send_telegram_notification(chat_id, "❌ Error saving your search", bot_token)
            
    except Exception as e:
        return send_telegram_notification(chat_id, f"❌ Error adding search: {str(e)}", bot_token)

def handle_list_command(chat_id, bot_token, bucket_name, user_id):
    """Handle /list command"""
    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    
    searches = config.get("searches", [])
    if not searches:
        message = """📋 *Your Searches*

You don't have any campsite searches yet, and no wilderness permit searches are configured.

Use `/add` to monitor campsites or `/addpermit` to monitor wilderness permits."""
        return send_telegram_notification(chat_id, message, bot_token)
    
    message_parts = ["📋 *Your Searches*\n"]
    
    for i, search in enumerate(searches, 1):
        status = "🟢 Enabled" if search.get("enabled", True) else "🔴 Disabled"
        search_text = f"""*{i}. {search["name"]}*
{status}
📅 {search["start_date"]} to {search["end_date"]}
"""
        if search.get("search_type") == "permit":
            permit_ids = search.get("permits") or search.get("parks", [])
            search_text += f"🏔️ Permits: {', '.join(map(str, permit_ids))}\n"
            if search.get("division_ids"):
                search_text += f"Division(s): {', '.join(map(str, search['division_ids']))}\n"
        else:
            parks_text = ", ".join(search["parks"])
            search_text += f"🏕️ Parks: {parks_text}\n🌙 Nights: {search.get('nights', 'auto')}\n"
        message_parts.append(search_text)
    
    message_parts.append("\nUse `/toggle <name>` to enable/disable or `/delete <name>` to remove.")
    
    return send_telegram_notification(chat_id, "\n".join(message_parts), bot_token)

def handle_archived_command(chat_id, bot_token, bucket_name, user_id):
    """Handle /archived command."""
    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)

    searches = config.get("archived_searches", [])
    if not searches:
        return send_telegram_notification(
            chat_id, "📦 You don't have any archived searches yet. Expired searches will appear here automatically.", bot_token
        )

    message = "📦 Your Archived Searches"
    footer = f"\n\n... and {len(searches)} more archived search(es)"
    for i, search in enumerate(searches, 1):
        name = search.get("name", "Unnamed Search")
        start_date = search.get("start_date", "Unknown")
        end_date = search.get("end_date", "Unknown")
        parks_text = ", ".join(map(str, search.get("parks", [])))
        entry = f"{i}. {name}\n📅 {start_date} to {end_date}\n🏕️ Parks: {parks_text}"
        if search.get("archived_at"):
            archived_date = search["archived_at"].split("T", 1)[0]
            entry += f"\n📦 Archived on: {archived_date}"
        remaining = len(searches) - i
        next_footer = f"\n\n... and {remaining} more archived search(es)" if remaining else ""
        candidate = f"{message}\n\n{entry}"
        if len(candidate) + len(next_footer) > 4000:
            break
        message = candidate
        footer = next_footer

    return send_telegram_notification(chat_id, message + footer, bot_token, parse_mode=None)

def handle_toggle_command(chat_id, message_text, bot_token, bucket_name, user_id):
    """Handle /toggle command"""
    parts = message_text.split(maxsplit=1)
    if len(parts) < 2:
        return send_telegram_notification(
            chat_id,
            "Usage: `/toggle <search_name>`\n\nExample: `/toggle Yosemite Trip`",
            bot_token
        )
    
    search_name = parts[1]
    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    
    # Find and toggle the search (case-insensitive)
    found = False
    found_search = None
    for search in config["searches"]:
        if search["name"].lower() == search_name.lower():
            found = True
            found_search = search
            search["enabled"] = not search.get("enabled", True)
            new_status = "enabled" if search["enabled"] else "disabled"
            
            if save_user_config(bucket_name, user_id, config):
                return send_telegram_notification(
                    chat_id,
                    f"✅ Search '{search['name']}' is now *{new_status}*",
                    bot_token
                )
            else:
                return send_telegram_notification(chat_id, "❌ Error saving changes", bot_token)
    
    if not found:
        return send_telegram_notification(
            chat_id,
            f"❌ Search '{search_name}' not found. Use `/list` to see your searches.",
            bot_token
        )

def handle_reminders_command(chat_id, message_text, bot_token, bucket_name, user_id):
    if chat_id != user_id:
        return send_telegram_notification(chat_id, "Manage permit reminders in a private chat with this bot.", bot_token)
    _, *args = message_text.split()
    action = args[0].lower() if args else "status"
    usage = (
        "`/reminders on` or `/reminders off` for 6:55 a.m. Pacific permit release reminders.\n"
        "Manage favorite permits in the Search Manager."
    )
    if len(args) > 1 or action not in ("status", "on", "off"):
        return send_telegram_notification(chat_id, usage, bot_token)

    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    if action in ("on", "off"):
        config["permit_release_reminders"] = action == "on"
        if not save_user_config(bucket_name, user_id, config):
            return send_telegram_notification(chat_id, "❌ Error saving changes", bot_token)

    status = "on" if config.get("permit_release_reminders") else "off"
    return send_telegram_notification(chat_id, f"Permit release reminders are *{status}*.\n\n{usage}", bot_token)


def handle_delete_command(chat_id, message_text, bot_token, bucket_name, user_id):
    """Handle /delete command"""
    parts = message_text.split(maxsplit=1)
    if len(parts) < 2:
        return send_telegram_notification(
            chat_id,
            "Usage: `/delete <search_name>`\n\nExample: `/delete Yosemite Trip`",
            bot_token
        )
    
    search_name = parts[1]
    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    
    # Find and remove the search (case-insensitive)
    original_count = len(config["searches"])
    found_search_name = None
    
    # First find the actual search name (preserve original casing for response)
    for search in config["searches"]:
        if search["name"].lower() == search_name.lower():
            found_search_name = search["name"]
            break
    
    # Remove searches that match (case-insensitive)
    config["searches"] = [s for s in config["searches"] if s["name"].lower() != search_name.lower()]
    
    if len(config["searches"]) < original_count:
        if save_user_config(bucket_name, user_id, config):
            return send_telegram_notification(
                chat_id,
                f"✅ Deleted search '{found_search_name or search_name}'",
                bot_token
            )
        else:
            return send_telegram_notification(chat_id, "❌ Error saving changes", bot_token)
    else:
        return send_telegram_notification(
            chat_id,
            f"❌ Search '{search_name}' not found. Use `/list` to see your searches.",
            bot_token
        )

def handle_delete_all_command(chat_id, bot_token, bucket_name, user_id):
    """Handle /deleteall command to remove all searches"""
    config = load_user_config(bucket_name, user_id)
    if not config:
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    
    searches = config.get("searches", [])
    if not searches:
        return send_telegram_notification(
            chat_id,
            "❌ You don't have any searches to delete.\n\nUse `/add` to create your first search!",
            bot_token
        )
    
    search_count = len(searches)
    
    # Clear all searches
    config["searches"] = []
    
    if save_user_config(bucket_name, user_id, config):
        return send_telegram_notification(
            chat_id,
            f"✅ Deleted all {search_count} search(es)!\n\nYour campsite monitoring has been reset. Use `/add` to create new searches.",
            bot_token
        )
    else:
        return send_telegram_notification(chat_id, "❌ Error saving changes", bot_token)

def handle_manual_check_request(chat_id, bot_token, bucket_name, user_id):
    """Handle /check command - manually trigger campsite checking via existing Lambda"""
    config = load_user_config(bucket_name, user_id)
    if not config:
        LOG.warning("Failed to load config for user %s", user_id)
        return send_telegram_notification(chat_id, "❌ Error loading your configuration", bot_token)
    
    enabled_searches = [s for s in config.get("searches", []) if s.get("enabled", True)]
    if not enabled_searches:
        return send_telegram_notification(
            chat_id,
            "❌ You don't have any enabled searches to check.\n\nUse `/add` to create a search or `/toggle` to enable existing ones.",
            bot_token
        )
    
    # Send initial status message
    has_permit_search = any(search.get("search_type") == "permit" for search in enabled_searches)
    resources = "campsites and wilderness permits" if has_permit_search else "campsites"
    status_message = f"🔍 Checking {len(enabled_searches)} search(es) for available {resources}...\n\nThis may take a few moments."
    send_telegram_notification(chat_id, status_message, bot_token)
    
    try:
        # Invoke the existing campsite checking Lambda
        LOG.debug("Invoking campbot Lambda for user %s", user_id)
        lambda_client = boto3.client('lambda')
        
        # Prepare payload for the campsite checking Lambda
        payload = {
            'user_id': str(user_id),
            'manual_check': True,
            'telegram_chat_id': chat_id,
            'telegram_bot_token': bot_token,
            'user_config': config
        }
        
        response = lambda_client.invoke(
            FunctionName='campbot',  # Your existing campsite checking Lambda
            Payload=json.dumps(payload)
        )
        
        LOG.debug("Lambda invocation completed with status: %s", response['StatusCode'])
        
        # Read the response
        response_payload = json.loads(response['Payload'].read().decode('utf-8'))
        
        # Check if the Lambda execution was successful
        if response['StatusCode'] == 200:
            if 'errorMessage' in response_payload:
                LOG.error("Campsite checker returned an error")
                error_msg = f"❌ Error during campsite check: {response_payload['errorMessage']}"
                return send_telegram_notification(chat_id, error_msg, bot_token)
            else:
                # The campbot Lambda already sent detailed results and summary to Telegram
                # No need to send additional message here
                return {"statusCode": 200, "body": "OK"}
        else:
            LOG.error("Lambda invocation failed with status code: %s", response['StatusCode'])
            return send_telegram_notification(
                chat_id, 
                "❌ Error invoking campsite checker. Please try again later.",
                bot_token
            )
            
    except Exception as e:
        LOG.error("Error invoking campbot Lambda: %s", type(e).__name__)
        error_message = f"❌ Error during manual check: {str(e)}\n\nPlease try again or contact support if the issue persists."
        return send_telegram_notification(chat_id, error_message, bot_token)

def handle_referral_start(event, bot_token, bucket_name, code, user, chat_id):
    try:
        joined, invite = access_control.redeem_invite(
            bucket_name, code, user, load_state_fn=access_control.load_access_state,
            save_state_fn=access_control.save_access_state,
        )
    except access_control.InviteError as error:
        send_telegram_notification(chat_id, str(error), bot_token)
        return

    load_user_config(bucket_name, joined["id"])

    mini_app_url = get_mini_app_url(event)
    keyboard = {"inline_keyboard": [[{
        "text": "🏕️ Open Campbot", "web_app": {"url": mini_app_url},
    }]]} if mini_app_url else None
    try:
        send_telegram_notification(
            chat_id, "🏕️ Welcome to Campbot! Open the app to find and follow campsites and permits.",
            bot_token, keyboard,
        )
        if mini_app_url:
            set_chat_menu_button(chat_id, bot_token, mini_app_url)
    finally:
        signup = (f"🎉 New Campbot user joined: {access_control.display_name(joined)} "
                  f"(invited by {invite['created_by_name']})")
        for admin_id in access_control.parse_admin_ids():
            try:
                send_telegram_notification(int(admin_id), signup, bot_token, parse_mode=None)
            except Exception as error:
                LOG.warning("Could not notify admin about a signup: %s", type(error).__name__)


def telegram_bot_handler(event, context):
    """
    Main Telegram Bot Lambda handler - processes incoming webhook messages
    """
    level = getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper(), logging.INFO)
    LOG.setLevel(level if isinstance(level, int) else logging.INFO)
    recgov.begin(context.get_remaining_time_in_millis() / 1000 if context else None, max_age=recgov.MANUAL_TTL)

    try:
        bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
        bucket_name = os.environ.get('CONFIG_BUCKET')

        if not bot_token:
            return {
                "statusCode": 500,
                "body": json.dumps({"error": "TELEGRAM_BOT_TOKEN not set"})
            }

        if not bucket_name:
            return {
                "statusCode": 500,
                "body": json.dumps({"error": "CONFIG_BUCKET not set"})
            }

        method, action, _ = mini_app_route(event)
        if method in ('GET', 'OPTIONS') or (method == 'POST' and action is not None):
            return handle_mini_app_request(
                event, bot_token, bucket_name, load_user_config, save_user_config, handle_manual_check_request
            )

        webhook_secret = os.environ.get('TELEGRAM_WEBHOOK_SECRET', '').strip()
        if not webhook_secret or not webhook_secret.isascii():
            print("WARNING: TELEGRAM_WEBHOOK_SECRET is missing or invalid; rejecting Telegram webhook")
            return {"statusCode": 403, "body": json.dumps({"error": "Forbidden"})}

        headers = event.get('headers') or {}
        provided_secret = next(
            (value for name, value in headers.items() if name.lower() == 'x-telegram-bot-api-secret-token'),
            None,
        )
        if (
            not isinstance(provided_secret, str)
            or not provided_secret.isascii()
            or not hmac.compare_digest(provided_secret, webhook_secret)
        ):
            print("Rejecting Telegram webhook: missing or invalid secret token")
            return {"statusCode": 403, "body": json.dumps({"error": "Forbidden"})}

        if 'body' not in event:
            return {
                "statusCode": 400,
                "body": json.dumps({"error": "No body in request"})
            }

        update = json.loads(event['body'])
        if 'message' not in update:
            return {"statusCode": 200, "body": "OK"}

        message = update['message']
        user = message.get('from') or {}
        user_id = user.get('id')
        admin_ids = access_control.parse_admin_ids()
        if not admin_ids:
            print("WARNING: ALLOWED_TELEGRAM_USER_IDS has no valid IDs; ignoring Telegram messages")
        chat_id = (message.get('chat') or {}).get('id')
        text = message.get('text') or ''
        referral = re.fullmatch(r'/start(?:@\w+)?\s+ref_([A-Za-z0-9_-]+)\s*', text)
        if admin_ids and type(user_id) is int and user_id == chat_id and referral:
            handle_referral_start(event, bot_token, bucket_name, referral[1], user, chat_id)
            return {"statusCode": 200, "body": "OK"}
        if not access_control.is_user_allowed(bucket_name, user_id, load_state_fn=access_control.load_access_state):
            print(f"Ignoring message from unauthorized Telegram user {user_id}")
            return {"statusCode": 200, "body": "OK"}

        LOG.debug("Received message from user %s", user_id)
        
        # Handle commands
        if text.startswith(('/start', '/help', '/app')):
            mini_app_url = get_mini_app_url(event) if chat_id == user_id else None
            if text.startswith('/app'):
                if mini_app_url:
                    send_telegram_notification(
                        chat_id, "Set up and manage campsite alerts below.", bot_token, mini_app_keyboard(mini_app_url)
                    )
                else:
                    unavailable = ("The Search Manager isn't available yet." if chat_id == user_id else
                                   "Open the search manager in a private chat with this bot.")
                    send_telegram_notification(chat_id, unavailable, bot_token)
            else:
                handle_start_command(chat_id, bot_token, mini_app_url)
            if mini_app_url:
                set_chat_menu_button(chat_id, bot_token, mini_app_url)
        elif re.match(r'/addpermit(?:@\w+)?(?:\s|$)', text):
            handle_add_command(chat_id, text, bot_token, bucket_name, user_id, permit_command=True)
        elif text.startswith('/add'):
            handle_add_command(chat_id, text, bot_token, bucket_name, user_id)
        elif text.startswith('/list'):
            handle_list_command(chat_id, bot_token, bucket_name, user_id)
        elif text.startswith('/archived'):
            handle_archived_command(chat_id, bot_token, bucket_name, user_id)
        elif text.startswith('/toggle'):
            handle_toggle_command(chat_id, text, bot_token, bucket_name, user_id)
        elif re.match(r'/reminders(?:@\w+)?(?:\s|$)', text):
            handle_reminders_command(chat_id, text, bot_token, bucket_name, user_id)
        elif text.startswith('/deleteall'):
            handle_delete_all_command(chat_id, bot_token, bucket_name, user_id)
        elif text.startswith('/delete'):
            handle_delete_command(chat_id, text, bot_token, bucket_name, user_id)
        elif text.startswith('/check'):
            handle_manual_check_request(chat_id, bot_token, bucket_name, user_id)
        else:
            # Unknown command
            help_message = """❓ *Unknown Command*

*Available Commands:*
• `/add` - Add a new campsite search
• `/addpermit` - Add a wilderness permit search
• `/reminders` - Manage 6:55 a.m. Pacific permit release reminders
• `/list` - Show your active searches  
• `/archived` - Show your archived searches
• `/toggle <name>` - Enable/disable a search
• `/delete <name>` - Remove a search
• `/deleteall` - Remove all searches (reset)
• `/check` - Manually check all your searches
• `/help` - Show help message

Type `/help` for more details!"""
            
            send_telegram_notification(chat_id, help_message, bot_token)
        
        return {"statusCode": 200, "body": "OK"}
        
    except Exception as e:
        LOG.error("Error in Telegram bot handler: %s", type(e).__name__)
        return {
            "statusCode": 500,
            "body": json.dumps({"error": str(e)})
        }

# AWS Lambda entry point (keeps existing name for compatibility)
def lambda_handler(event, context):
    """AWS Lambda entry point - delegates to telegram_bot_handler"""
    return telegram_bot_handler(event, context)
