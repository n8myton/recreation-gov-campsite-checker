#!/usr/bin/env python3
"""
Multi-user Lambda function for scheduled campsite monitoring.
Loads per-user search configurations from S3 and checks multiple campsite/date combinations.
Sends notifications via Telegram when availability is found.
"""

import json
import logging
import urllib.request
import urllib.parse
import os
import boto3
from datetime import date, datetime, timedelta, timezone
from html import escape
import re

import recgov
from notification_history import load_notifications, notification_entry, record_notification
from permit_reminders import REMINDER_TIME, TARGET_REMINDERS, send_reminders, upcoming_targets

LOG = logging.getLogger(__name__)

# Manual checks must leave the calling Lambda and API Gateway time to respond.
MANUAL_CHECK_BUDGET = 22

# Load environment variables when running locally (only import dotenv if available)
try:
    from dotenv import load_dotenv
    if os.path.exists('.env'):
        load_dotenv()
except ImportError:
    # dotenv not available (e.g., in Lambda), which is fine
    pass

# Import your camping functionality
try:
    from camping import RecreationClient, generate_human_output, check_park
    CAMPING_AVAILABLE = True
except ImportError:
    CAMPING_AVAILABLE = False
    LOG.warning("Camping module not available")

try:
    from permits import check_permit, generate_permit_human_output
    PERMITS_AVAILABLE = True
except ImportError:
    PERMITS_AVAILABLE = False
    LOG.warning("Permits module not available")

def load_user_config(bucket_name, user_id):
    """Load user-specific search configuration from S3"""
    s3 = boto3.client('s3')
    config_key = f"users/telegram_{user_id}.json"
    
    try:
        response = s3.get_object(Bucket=bucket_name, Key=config_key)
        config_content = response['Body'].read().decode('utf-8')
        return json.loads(config_content)
    except s3.exceptions.NoSuchKey:
        return None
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

def get_all_user_configs(bucket_name, *, reminders_only=False):
    """Get all user configurations for scheduled monitoring"""
    s3 = boto3.client('s3')
    user_configs = []
    
    try:
        response = s3.list_objects_v2(Bucket=bucket_name, Prefix="users/telegram_")
        
        if 'Contents' not in response:
            return []

        try:
            state = s3.get_object(Bucket=bucket_name, Key="access/state.json")
            revoked_users = set(json.loads(state["Body"].read()).get("revoked_users", ()))
        except Exception as error:
            LOG.debug("Could not read Telegram revocations: %s", type(error).__name__)
            revoked_users = set()
        admin_ids = {
            value for raw in os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
            if re.fullmatch(r"[0-9]+", value := raw.strip())
        }
        
        for obj in response['Contents']:
            if re.fullmatch(r"users/telegram_[0-9]+\.json", obj['Key']):
                user_id = obj['Key'].replace('users/telegram_', '').replace('.json', '')
                if user_id in revoked_users and user_id not in admin_ids:
                    continue
                config = load_user_config(bucket_name, user_id)
                if not config:
                    continue
                include = (config.get("permit_release_reminders") or config.get(TARGET_REMINDERS)) if reminders_only else (
                    config.get("searches") or build_favorite_weekend_search(config)
                    or build_favorite_permit_weekend_searches(config)
                )
                if include:
                    # Add metadata for notification routing
                    config['_user_id'] = user_id
                    user_configs.append(config)
        
        return user_configs
    except Exception as e:
        LOG.error("Error loading all user configs: %s", e)
        return []

def _parse_availability_summary(line):
    park, separator, availability = line.rpartition(": ")
    if not separator or "🏕" not in park:
        return None

    sites = re.match(r'(\d+)\s+site', availability, re.IGNORECASE)
    if not sites:
        return None
    mixed = re.search(r'; (\d+) mixed-site plan', availability)
    park_name = park.replace("🏕", "").strip().rsplit(" (", 1)[0]
    return park_name, int(sites.group(1)), int(mixed.group(1)) if mixed else 0


def format_campsite_availability_message(camping_output, has_availabilities, search_name=None, park_ids=None):
    """
    Format camping availability results into a nice notification message
    """
    if "Something went wrong" in camping_output:
        title = "🚨 Campbot Error"
        if search_name:
            message = f"🚨 Error checking '{search_name}': Campbot is broken! Please help :'("
        else:
            message = "🚨 Campbot is broken! Please help :'("
        return message, title, 1
    
    if not has_availabilities:
        return None, None, 0  # Don't notify for no availability
    
    # Parse the camping output to extract available sites
    lines = camping_output.strip().split('\n')
    first_line = lines[0] if lines else "Campsites found!"
    
    available_site_strings = []
    mixed_plan_details = []
    for line in lines:
        summary = _parse_availability_summary(line)
        if summary:
            park_name, site_count, mixed_count = summary
            if site_count:
                available_site_strings.append(f"{site_count} site(s) available in {park_name}")
            if mixed_count:
                available_site_strings.append(f"{mixed_count} mixed-site plan(s) available in {park_name}")
                mixed_plan_details.append(park_name)
        elif line.startswith(("  * Mixed-site plan ", "    * Site ")):
            mixed_plan_details.append(line)
    
    if available_site_strings:
        # Create an exciting notification message
        if search_name:
            message = f"🎉 FOUND: {search_name}\n\n{first_line} 🏕🏕🏕\n\n"
        else:
            message = f"🎉 {first_line} 🏕🏕🏕\n\n"
        
        message += "\n".join(available_site_strings)
        
        # Add booking links for each park
        if park_ids:
            message += "\n\n📅 Book now:\n"
            for park_id in park_ids:
                message += f"https://www.recreation.gov/camping/campgrounds/{park_id}\n"
        else:
            message += f"\n\n🏕 Book now! 🏕"
        
        if mixed_plan_details:
            message += "\n\n" + sanitize_for_telegram("\n".join(mixed_plan_details))

        title = f"🏕 CAMPSITES FOUND!"
        if search_name:
            title = f"🏕 {search_name.upper()}"
        
        return message, title, 1  # High priority for availability
    
    return None, None, 0  # Don't notify if no specific availability found

def format_permit_availability_message(result):
    title = "🏔️ PERMITS FOUND!"
    message = f"<b>FOUND: {escape(result['search_name'])}</b>\n\n"
    message += sanitize_for_telegram(result["camping_output"])
    if result["permits"]:
        message += "\n\n📅 <b>Book now:</b>\n"
        message += "\n".join(
            f"https://www.recreation.gov/permits/{escape(str(permit_id))}"
            for permit_id in result["permits"]
        )
    return message, title, 1

def extract_site_count_from_output(camping_output):
    """Extract the total number of available sites from camping output"""
    if not camping_output:
        return 0
    
    return sum(
        summary[1]
        for line in camping_output.splitlines()
        if (summary := _parse_availability_summary(line))
    )

def should_notify_availability_change(result, last_state):
    """
    Determine if we should notify based on availability state changes
    Returns: (should_notify, reason, new_state)
    """
    current_has_sites = result.get('has_availabilities', False)
    is_permit = result.get('search_type') == 'permit'
    camping_output = result.get('camping_output') or ''
    if 'available_count' in result:
        current_count = result['available_count']
    else:
        current_count = extract_site_count_from_output(camping_output) if current_has_sites else 0
    has_mixed_plans = not is_permit and current_has_sites and any(
        summary[2]
        for line in camping_output.splitlines()
        if (summary := _parse_availability_summary(line))
    )
    
    # Create current state
    current_state = {
        'has_sites': current_has_sites,
        'site_count': current_count,
        'last_checked': datetime.now().isoformat()
    }
    if has_mixed_plans:
        current_state['has_mixed_site_plans'] = True
    if 'favorite_weekends' in result:
        failed_parks = set(result.get('failed_parks', []))
        previous_weekends = (last_state or {}).get('favorite_weekends', [])
        current_state['favorite_weekends'] = sorted(set(result['favorite_weekends']).union(
            weekend for weekend in previous_weekends if weekend.partition(':')[0] in failed_parks
        ))
    if 'favorite_permit_dates' in result:
        current_state['favorite_permit_dates'] = result['favorite_permit_dates']
    
    # If no previous state, notify if we have availability
    if not last_state:
        if current_has_sites:
            return True, "first_availability_found", current_state
        else:
            return False, "no_availability", current_state
    
    previous_has_sites = last_state.get('has_sites', False)
    previous_count = last_state.get('site_count', 0)
    if 'favorite_weekends' in current_state:
        if set(current_state['favorite_weekends']) - set(last_state.get('favorite_weekends', [])):
            return True, "new_favorite_weekend", current_state
        return False, "availability_unchanged", current_state
    if 'favorite_permit_dates' in current_state:
        if set(current_state['favorite_permit_dates']) - set(last_state.get('favorite_permit_dates', [])):
            return True, "new_favorite_permit_date", current_state
        return False, "availability_unchanged", current_state
    
    # Case 1: New availability (none → some)
    if current_has_sites and not previous_has_sites:
        return True, "new_availability", current_state
    
    # Case 2: Availability disappeared (some → none) - don't notify for this
    if not current_has_sites and previous_has_sites:
        return False, "availability_disappeared", current_state
    
    # Case 3: Both have availability - check for significant increases
    if current_has_sites and previous_has_sites:
        if has_mixed_plans and not last_state.get('has_mixed_site_plans', False):
            return True, "new_mixed_site_plans", current_state
        if not is_permit and current_count > 0 and previous_count == 0:
            return True, "new_single_site_availability", current_state
        # Notify if availability doubled or increased by at least 3 sites
        if (current_count >= previous_count * 2 and current_count > previous_count + 2) or \
           (current_count >= previous_count + 5):
            return True, "significant_increase", current_state
        else:
            return False, "availability_unchanged", current_state
    
    # Case 4: No availability in either state
    return False, "no_availability", current_state

def is_search_expired(search_config, reference_date=None):
    """Return whether the search's checkout date has passed."""
    try:
        end_date = datetime.strptime(search_config.get('end_date'), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return False

    if isinstance(reference_date, datetime):
        today = reference_date.date()
    elif isinstance(reference_date, date):
        today = reference_date
    else:
        today = datetime.now().date()
    return end_date < today

def archive_expired_searches(user_config, reference_date=None):
    """Move expired searches out of the active list."""
    active_searches = []
    expired_searches = []
    for search in user_config.get('searches', []):
        if is_search_expired(search, reference_date):
            expired_searches.append(search)
        else:
            active_searches.append(search)

    if not expired_searches:
        return []

    archived_at = datetime.now().isoformat()
    for search in expired_searches:
        search['enabled'] = False
        search['archived_at'] = archived_at
    user_config['searches'] = active_searches
    user_config.setdefault('archived_searches', []).extend(expired_searches)
    return expired_searches

def search_availability_settings(search_config):
    return {key: value for key, value in search_config.items()
            if key not in ("enabled", "priority", "last_availability_state")}


def build_favorite_weekend_search(user_config, reference_date=None):
    alerts = user_config.get("favorite_weekend_alerts", {})
    favorites = user_config.get("favorites", [])
    if not alerts.get("enabled") or not favorites:
        return None
    today = reference_date if reference_date is not None else datetime.now(timezone.utc).date()
    start = today - timedelta(days=1) if reference_date is None and today.weekday() == 5 else today
    end = today + timedelta(weeks=alerts.get("weeks", 12))
    return {
        "name": "Favorite campgrounds (Fri–Sat)",
        "parks": [park["id"] for park in favorites],
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "nights": 2,
        "weekends_only": True,
        "allow_mixed_sites": False,
        "last_availability_state": alerts.get("last_availability_state"),
    }


def build_favorite_permit_weekend_searches(user_config, reference_date=None):
    alerts = user_config.get("favorite_permit_weekend_alerts", {})
    if not alerts.get("enabled"):
        return []
    favorites_by_permit = {}
    for favorite in user_config.get("favorite_permits", []):
        favorites_by_permit.setdefault(favorite["permit_id"], []).append(favorite)
    today = reference_date if reference_date is not None else recgov.today()
    end = today + timedelta(weeks=alerts.get("weeks", 12))
    states = alerts.get("last_availability_states", {})
    searches = []
    for permit_id, favorites in favorites_by_permit.items():
        divisions = [favorite.get("division_id") for favorite in favorites]
        label = favorites[0].get("permit_name") or favorites[0].get("name") or permit_id
        searches.append({
            "name": f"{label} · Favorite permits (Fri–Sat)",
            "search_type": "permit",
            "permits": [permit_id],
            "division_ids": list(dict.fromkeys(divisions)) if all(divisions) else [],
            "start_date": today.isoformat(),
            "end_date": end.isoformat(),
            "weekends_only": True,
            "group_size": alerts.get("group_size", 2),
            "last_availability_state": states.get(permit_id),
        })
    return searches


def process_search(search_config, *, favorite_weekends=False):
    """Process a single search configuration"""
    if not search_config.get('enabled', True):
        return None
    
    try:
        if search_config.get('search_type') == 'permit':
            if favorite_weekends:
                return process_permit_search(search_config, favorite_weekends=True)
            return process_permit_search(search_config)

        parks = search_config['parks']
        start_date = datetime.strptime(search_config['start_date'], '%Y-%m-%d')
        end_date = datetime.strptime(search_config['end_date'], '%Y-%m-%d')
        search_name = search_config.get('name', 'Unnamed Search')
        allow_mixed_sites = search_config.get("allow_mixed_sites", False)
        
        LOG.debug("Processing search: %s", search_name)
        
        # Check each park
        info_by_park_id = {}
        failed_parks = set()
        last_park_error = None
        for park_id in parks:
            try:
                info_by_park_id[park_id] = check_park(
                    park_id,
                    start_date,
                    end_date,
                    search_config.get('campsite_type'),
                    search_config.get('campsite_ids', ()),
                    nights=search_config.get('nights'),
                    weekends_only=search_config.get('weekends_only', False),
                    excluded_site_ids=[],
                    allow_mixed_sites=allow_mixed_sites,
                    not_before=recgov.today(),
                )
            except Exception as error:
                if not favorite_weekends:
                    raise
                last_park_error = error
                failed_parks.add(str(park_id))
                LOG.warning("Could not check favorite campground %s: %s", park_id, error)
        if last_park_error is not None and not info_by_park_id:
            raise last_park_error
        
        # Generate human-readable output
        camping_output, has_availabilities = generate_human_output(
            info_by_park_id,
            start_date,
            end_date,
            gen_campsite_info=True
        )
        
        result = {
            'search_name': search_name,
            'camping_output': camping_output,
            'has_availabilities': has_availabilities,
            'parks': list(info_by_park_id) if favorite_weekends else parks,
            'date_range': f"{search_config['start_date']} to {search_config['end_date']}",
            'priority': search_config.get('priority', 'normal')
        }
        if favorite_weekends:
            if failed_parks:
                result['failed_parks'] = sorted(failed_parks)
            result['favorite_weekends'] = sorted({
                f"{park_id}:{stay['start']}"
                for park_id, (_, _, dates_by_site, *_) in info_by_park_id.items()
                for stays in dates_by_site.values()
                for stay in stays
            })
        return result
        
    except Exception as e:
        result = {
            'search_name': search_config.get('name', 'Unknown'),
            'error': str(e),
            'has_availabilities': False
        }
        if isinstance(e, recgov.Unavailable) or getattr(e, 'status_code', None) in recgov.BACKOFF:
            result['transient'] = True
        return result

def process_permit_search(search_config, *, favorite_weekends=False):
    if not PERMITS_AVAILABLE:
        raise RuntimeError("Permits module not available")

    permits = search_config.get('permits') or search_config.get('parks', [])
    start_date = datetime.strptime(search_config['start_date'], '%Y-%m-%d')
    end_date = datetime.strptime(search_config['end_date'], '%Y-%m-%d')
    search_name = search_config.get('name', 'Unnamed Search')
    LOG.debug("Processing permit search: %s", search_name)

    today = datetime.combine(recgov.today(), datetime.min.time())
    if start_date < today <= end_date:
        start_date = today

    info_by_permit_id = {
        permit_id: check_permit(
            permit_id,
            start_date,
            end_date,
            division_ids=search_config.get('division_ids', ()),
            group_size=search_config.get('group_size', 1),
            weekends_only=search_config.get('weekends_only', False),
        )
        for permit_id in permits
    }
    output, has_availabilities = generate_permit_human_output(info_by_permit_id, start_date, end_date)
    favorite_dates = sorted(f"{division_id}:{day}" for info in info_by_permit_id.values()
                            for division_id, dates in info[2].items() for day in dates) if favorite_weekends else []
    return {
        'search_type': 'permit',
        'permits': permits,
        'available_count': sum(info[0] for info in info_by_permit_id.values()),
        'camping_output': output,
        'has_availabilities': has_availabilities,
        'search_name': search_name,
        'date_range': f"{search_config['start_date']} to {search_config['end_date']}",
        'priority': search_config.get('priority', 'normal'),
        **({'favorite_permit_dates': favorite_dates} if favorite_weekends else {}),
    }

def notify_user(result, user_config, search_config, *, record_check_time=False):
    """Send notifications to a user via their preferred channels with state-based change detection"""
    notifications_sent = 0
    
    # Check for errors - only notify for important ones (not transient API issues)
    if result.get('error'):
        if not result.get('transient') and _should_notify_error(result.get('error')):
            return _send_error_notification(result, user_config)
        else:
            # Transient error (429, timeout, etc.) - log but don't notify
            LOG.warning("Transient error for '%s': %s (not notifying user)", result.get('search_name'), result['error'])
            return 0
    
    search_name = result.get('search_name', 'Unknown')
    last_state = search_config.get('last_availability_state')
    
    should_notify, reason, new_state = should_notify_availability_change(result, last_state)
    
    if record_check_time or not last_state or any(
        new_state.get(key, default) != last_state.get(key, default)
        for key, default in (('has_sites', False), ('site_count', 0), ('has_mixed_site_plans', False),
                             ('favorite_weekends', []), ('favorite_permit_dates', []))
    ):
        search_config['last_availability_state'] = new_state
        LOG.debug("Updated availability state for '%s': %s", search_name, reason)
    
    if not should_notify:
        return 0
    
    # Proceed with notification - enhance message with reason
    try:
        is_permit = result.get('search_type') == 'permit'
        if is_permit:
            message, title, priority = format_permit_availability_message(result)
        else:
            message, title, priority = format_campsite_availability_message(
                result['camping_output'],
                result['has_availabilities'],
                result['search_name'],
                result.get('parks')
            )
        
        if not message:  # No message to send
            return 0
            
        # Enhance message based on the reason for notification
        if reason == "first_availability_found":
            message = f"🎉 NEW: First availability found!\n\n{message}"
        elif reason == "new_availability":
            message = f"🎉 NEW: Availability just appeared!\n\n{message}"
        elif reason == "new_favorite_weekend":
            message = f"🎉 NEW: A Friday + Saturday stay just opened!\n\n{message}"
        elif reason == "new_favorite_permit_date":
            message = f"🎉 NEW: A Friday or Saturday permit just opened!\n\n{message}"
        elif reason == "significant_increase":
            site_count = new_state.get('site_count', 0)
            if is_permit:
                message = f"📈 MORE PERMIT AVAILABILITY: Now {site_count} divisions available!\n\n{message}"
            else:
                message = f"📈 MORE SITES: Now {site_count} sites available!\n\n{message}"
        
        # Adjust priority based on search config
        if result.get('priority') == 'high':
            priority = max(priority, 1)
        
        notification_settings = user_config.get('notification_settings', {})
        
        # Send Telegram notification if enabled
        if notification_settings.get('telegram_enabled', True):
            user_id = user_config.get('_user_id')
            if user_id:
                try:
                    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
                    if bot_token:
                        if title and title != "Campsite Alert":
                            formatted_message = f"<b>{title}</b>\n\n{message}"
                        else:
                            formatted_message = message
                        
                        telegram_result = send_telegram_notification(bot_token, user_id, formatted_message)
                    if bot_token and telegram_result and telegram_result.get('ok'):
                        notifications_sent += 1
                        record_delivered_notification(user_id, "permit" if is_permit else "campground",
                                                      search_name, formatted_message)
                        result['telegram_notification_sent'] = True
                        result['notification_reason'] = reason
                        LOG.info("Sent notification to user %s: %s", user_id, reason)
                except Exception as telegram_error:
                    LOG.error("Failed to send Telegram notification to user %s: %s", user_id, type(telegram_error).__name__)
                    result['telegram_notification_error'] = str(telegram_error)
        
        return notifications_sent
        
    except Exception as notification_error:
        LOG.error("Error in notify_user: %s", notification_error)
        result['notification_error'] = str(notification_error)
        return 0

def _should_notify_error(error_message):
    """
    Determine if an error should trigger a user notification.
    Returns False for transient errors (rate limiting, timeouts).
    Returns True for important errors (config issues, persistent failures).
    """
    error_lower = str(error_message).lower()
    
    # Transient errors that shouldn't notify users
    transient_indicators = [
        '429',  # Rate limiting
        'rate limit',
        'too many requests',
        'timeout',
        'timed out',
        'connection',
        'network',
        'temporarily unavailable',
        'service unavailable',
        '503',  # Service unavailable
        '502',  # Bad gateway
        '504',  # Gateway timeout
    ]
    
    for indicator in transient_indicators:
        if indicator in error_lower:
            return False
    
    # All other errors should notify (config issues, invalid park IDs, etc.)
    return True

def _send_error_notification(result, user_config):
    """Send error notifications immediately (no state checking needed)"""
    message = f"🚨 Error checking '{result['search_name']}': {result['error']}"
    title = "Search Error"
    priority = 1
    notifications_sent = 0
    
    notification_settings = user_config.get('notification_settings', {})
    
    # Send Telegram notification if enabled
    if (notification_settings.get('telegram_enabled', True)
        and user_config.get("settings", {}).get("notifications", {}).get("error_alerts", True)):
        user_id = user_config.get('_user_id')
        if user_id:
            try:
                bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
                if bot_token:
                    formatted_message = f"<b>{title}</b>\n\n{message}"
                    telegram_result = send_telegram_notification(bot_token, user_id, formatted_message)
                if bot_token and telegram_result and telegram_result.get('ok'):
                    notifications_sent += 1
                    record_delivered_notification(user_id, "error", title, formatted_message)
                    result['telegram_notification_sent'] = True
                    LOG.info("Sent error notification to user %s", user_id)
            except Exception as telegram_error:
                LOG.error("Failed to send Telegram error notification to user %s: %s", user_id, type(telegram_error).__name__)
                result['telegram_notification_error'] = str(telegram_error)
    
    return notifications_sent

def record_delivered_notification(user_id, kind, title, message):
    bucket = os.environ.get("CONFIG_BUCKET")
    if bucket:
        record_notification(bucket, user_id, notification_entry(kind, title, message))

def sanitize_for_telegram(text):
    """Sanitize text for safe Telegram sending"""
    if not text:
        return "No details available"
    
    # Remove or replace problematic characters
    text = str(text)
    
    # Remove HTML tags that might conflict
    import re
    text = re.sub(r'<[^>]+>', '', text)
    
    # Replace problematic characters
    text = text.replace('&', '&amp;')
    text = text.replace('<', '&lt;')
    text = text.replace('>', '&gt;')
    
    # Limit length to avoid message too long errors
    if len(text) > 3000:
        text = text[:2950] + "...\n\n[Message truncated]"
    
    return text

def send_telegram_notification(bot_token, chat_id, message, *, parse_mode="HTML"):
    """Send a message to Telegram"""
    try:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        
        # First try with HTML parsing
        data = {
            'chat_id': chat_id,
            'text': message,
        }
        if parse_mode:
            data['parse_mode'] = parse_mode
        
        encoded_data = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(url, data=encoded_data)
        
        with urllib.request.urlopen(req) as response:
            result = response.read().decode()
            return json.loads(result)
            
    except Exception as e:
        if not parse_mode:
            LOG.debug("Telegram plain send failed: %s", type(e).__name__)
            return None
        LOG.debug("Telegram HTML send failed: %s", type(e).__name__)
        
        # Fallback: try without any parsing
        try:
            # Strip all HTML tags and send as plain text
            import re
            plain_text = re.sub(r'<[^>]+>', '', message)
            
            data = {
                'chat_id': chat_id,
                'text': plain_text
            }
            
            encoded_data = urllib.parse.urlencode(data).encode()
            req = urllib.request.Request(url, data=encoded_data)
            
            with urllib.request.urlopen(req) as response:
                result = response.read().decode()
                return json.loads(result)
                
        except Exception as fallback_error:
            LOG.error("Failed to send Telegram message (both HTML and plain): %s", type(fallback_error).__name__)
            return None

def notify_archived_searches(bot_token, chat_id, archived):
    details = "\n".join(
        escape(f"• {search.get('name', 'Unnamed Search')}: "
               f"{search.get('start_date', 'Unknown')} to {search['end_date']}")
        for search in archived
    )
    message = f"📦 <b>Auto-archived expired searches</b>\n\n{details}\n\nUse /archived to view them."
    result = send_telegram_notification(bot_token, chat_id, message)
    delivered = bool(result and result.get('ok'))
    if delivered:
        record_delivered_notification(chat_id, "archive", "Expired searches archived", message)
    return delivered

def handle_manual_check(event, context):
    """Handle manual check requests from Telegram bot"""
    try:
        user_id = event.get('user_id')
        chat_id = event.get('telegram_chat_id')
        bot_token = event.get('telegram_bot_token')
        bucket_name = os.environ.get('CONFIG_BUCKET')
        
        LOG.debug("Manual check for user %s, chat %s", user_id, chat_id)
        
        if not CAMPING_AVAILABLE:
            error_msg = "❌ Camping module not available"
            if bot_token and chat_id:
                send_telegram_notification(bot_token, chat_id, error_msg)
            return {
                "statusCode": 500,
                "body": json.dumps({"error": error_msg})
            }
        
        # Load user configuration
        user_config = event.get('user_config')
        if user_config is None:
            user_config = load_user_config(bucket_name, user_id)
        if not user_config:
            error_msg = "❌ No searches found for your account"
            if bot_token and chat_id:
                send_telegram_notification(bot_token, chat_id, error_msg)
            return {
                "statusCode": 404,
                "body": json.dumps({"error": "No searches found"})
            }
        
        archived = []
        archive_saved = False
        reference_date = datetime.now().date()
        if any(is_search_expired(search, reference_date) for search in user_config.get("searches", [])):
            latest_config = load_user_config(bucket_name, user_id)
            if latest_config is not None:
                user_config = latest_config
                archived = archive_expired_searches(user_config)
                archive_saved = bool(archived and save_user_config(bucket_name, user_id, user_config))
            else:
                archived = archive_expired_searches(user_config)
        if archived:
            if archive_saved:
                if bot_token and chat_id:
                    notify_archived_searches(bot_token, chat_id, archived)
            elif bot_token and chat_id:
                send_telegram_notification(bot_token, chat_id, "⚠️ Couldn't save the expired searches to your archive.")

        # Extract searches from user config
        user_searches = user_config.get('searches', [])
        if not user_searches and not archive_saved:
            error_msg = "❌ No searches configured for your account"
            if bot_token and chat_id:
                send_telegram_notification(bot_token, chat_id, error_msg)
            return {
                "statusCode": 404,
                "body": json.dumps({"error": "No searches configured"})
            }
        
        # Filter enabled searches
        enabled_searches = [s for s in user_searches if s.get('enabled', True)]
        if not enabled_searches and not archive_saved:
            error_msg = "❌ No enabled searches found"
            if bot_token and chat_id:
                send_telegram_notification(bot_token, chat_id, error_msg)
            return {
                "statusCode": 404,
                "body": json.dumps({"error": "No enabled searches"})
            }
        
        LOG.debug("Processing %s enabled searches for user %s", len(enabled_searches), user_id)
        
        # Process each search
        results = []
        availabilities_found = 0
        
        for search_config in enabled_searches:
            try:
                search_name = search_config.get('name', 'Unnamed Search')
                
                result = process_search(search_config)
                
                # Send immediate notification if availability found
                if result.get('has_availabilities') and bot_token and chat_id:
                    availabilities_found += 1
                    
                    if result.get('search_type') == 'permit':
                        message, title, _ = format_permit_availability_message(result)
                        message = f"<b>{title}</b>\n\n{message}"
                    else:
                        safe_output = sanitize_for_telegram(result.get('camping_output', 'Availability found but no details available'))
                        message = f"🎉 <b>FOUND: {search_name}</b>\n\n{safe_output}\n\n"
                        park_ids = result.get('parks', [])
                        if park_ids:
                            message += "📅 <b>Book now:</b>\n"
                            for park_id in park_ids:
                                message += f"https://www.recreation.gov/camping/campgrounds/{park_id}\n"
                        else:
                            message += "🏕 Book now! 🏕"
                    
                    delivery = send_telegram_notification(bot_token, chat_id, message)
                    if (delivery or {}).get("ok"):
                        record_delivered_notification(user_id, result.get("search_type", "campground"), search_name, message)
                    LOG.info("Sent availability notification for %s", search_name)
                elif result.get('error') and bot_token and chat_id:
                    # Only notify for important errors (not transient API issues)
                    if (not result.get('transient') and _should_notify_error(result['error'])
                        and user_config.get("settings", {}).get("notifications", {}).get("error_alerts", True)):
                        error_message = f"⚠️ <b>Error in search: {search_name}</b>\n\n{result['error']}\n\nPlease check your search criteria."
                        delivery = send_telegram_notification(bot_token, chat_id, error_message)
                        if (delivery or {}).get("ok"):
                            record_delivered_notification(user_id, "error", search_name, error_message)
                        LOG.info("Sent error notification for %s", search_name)
                    else:
                        LOG.warning("Transient error for %s (not notifying): %s", search_name, result['error'])
                
                results.append(result)
                
            except Exception as search_error:
                LOG.error("Error processing search %s: %s", search_config.get('name', 'Unknown'), type(search_error).__name__)
                error_result = {
                    'search_name': search_config.get('name', 'Unknown'),
                    'user_id': user_id,
                    'has_availabilities': False,
                    'error': str(search_error)
                }
                results.append(error_result)
        
        # Send summary message
        unavailable = len([r for r in results if r.get('transient')])
        errors = len([r for r in results if r.get('error') and not r.get('transient')])
        if availabilities_found > 0:
            summary = f"✅ <b>Manual Check Complete!</b>\n\n🎉 Found availability in {availabilities_found} of {len(enabled_searches)} searches!\n\nDetailed results were sent above. 🏕️"
        elif enabled_searches and unavailable == len(enabled_searches):
            summary = "✅ <b>Manual Check Complete!</b>"
        elif enabled_searches:
            summary = f"✅ <b>Manual Check Complete!</b>\n\n❌ No availability found in {len(enabled_searches) - unavailable} search(es).\n\nI'll keep monitoring automatically. 🔍"
        else:
            summary = "✅ <b>Manual Check Complete!</b>\n\nNo enabled searches remain to check."
        
        if unavailable:
            summary += (f"\n\n⏳ {unavailable} search(es) couldn't be checked right now because Recreation.gov "
                        "is limiting requests or time ran out. They'll be retried automatically.")

        if errors > 0:
            summary += f"\n\n⚠️ {errors} search(es) had errors - check your search criteria."
        
        if bot_token and chat_id:
            send_telegram_notification(bot_token, chat_id, summary)
        
        return {
            "statusCode": 200,
            "body": json.dumps({
                "message": "Manual check completed",
                "availabilities_found": availabilities_found,
                "total_searches": len(enabled_searches),
                "errors": errors,
                "results": results
            })
        }
        
    except Exception as e:
        LOG.error("Error in handle_manual_check: %s", type(e).__name__)
        error_msg = f"❌ Error during manual check: {str(e)}"
        
        if event.get('telegram_bot_token') and event.get('telegram_chat_id'):
            send_telegram_notification(event.get('telegram_bot_token'), event.get('telegram_chat_id'), error_msg)
        
        return {
            "statusCode": 500,
            "body": json.dumps({"error": str(e)})
        }

def check_permit_release_reminders(bucket_name):
    now = recgov.now()
    if (now.hour, now.minute) != REMINDER_TIME:
        return 0
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")

    def notify(user_id, text):
        response = send_telegram_notification(bot_token, user_id, text, parse_mode=None)
        if (response or {}).get("ok"):
            record_notification(bucket_name, user_id, notification_entry("reminder", "Permit release reminder", text))
        return response

    configs = get_all_user_configs(bucket_name, reminders_only=True)
    if not configs:
        return 0
    s3 = boto3.client("s3") if bot_token else None
    sent = 0
    today = now.date()
    for config in configs:
        user_id = config["_user_id"]
        try:
            if upcoming_targets(config, today) != config.get(TARGET_REMINDERS, []):
                latest = load_user_config(bucket_name, user_id)
                if latest is not None:
                    config = latest
                    targets = upcoming_targets(latest, today)
                    if targets != latest.get(TARGET_REMINDERS, []):
                        save_user_config(bucket_name, user_id, {**latest, TARGET_REMINDERS: targets})
            if s3 is not None and config.get("permit_release_reminders"):
                sent += send_reminders(s3, bucket_name, user_id, config, today, notify)
        except Exception as error:
            LOG.error("Permit release reminder check failed for user %s: %s", user_id, type(error).__name__)
    return sent


def campsite_checker_handler(event, context):
    """
    Main Campsite Checker Lambda handler
    Supports both scheduled monitoring and manual check requests from Telegram bot
    """
    level = getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper(), logging.INFO)
    level = level if isinstance(level, int) else logging.INFO
    LOG.setLevel(level)

    if CAMPING_AVAILABLE:
        logging.getLogger('camping').setLevel(level)
        logging.getLogger(RecreationClient.__module__).setLevel(level)
        RecreationClient.clear_cache()

    manual = bool(event.get('manual_check') and event.get('user_id'))
    remaining = context.get_remaining_time_in_millis() / 1000 if context else None
    if manual:
        remaining = min(remaining or MANUAL_CHECK_BUDGET, MANUAL_CHECK_BUDGET)
    recgov.begin(remaining, max_age=recgov.MANUAL_TTL if manual else None)

    try:
        # Check if this is a manual check request from Telegram bot
        if manual:
            return handle_manual_check(event, context)
        
        # Scheduled monitoring logic - multi-user mode
        bucket_name = os.environ.get('CONFIG_BUCKET')
        
        if not bucket_name:
            error_msg = "CONFIG_BUCKET environment variable not set"
            LOG.error("%s", error_msg)
            return {
                "statusCode": 500,
                "body": json.dumps({"error": error_msg})
            }
        
        notifications_sent = 0
        try:
            notifications_sent = check_permit_release_reminders(bucket_name)
        except Exception as error:
            LOG.error("Permit release reminder check failed: %s", type(error).__name__)

        if not CAMPING_AVAILABLE:
            error_msg = "Camping module not available"
            LOG.error("%s", error_msg)
            return {
                "statusCode": 500,
                "body": json.dumps({"error": error_msg})
            }
        
        user_configs = get_all_user_configs(bucket_name)
        active_configs = [config for config in user_configs if not recgov.user_is_quiet(config)]
        if not active_configs and (user_configs or recgov.is_quiet_hours()):
            LOG.info("Quiet hours; skipping scheduled check")
            return {
                "statusCode": 200,
                "body": json.dumps({
                    "message": "Quiet hours",
                    "total_searches": 0,
                    "archived_searches": 0,
                    "availabilities_found": 0,
                    "notifications_sent": notifications_sent,
                    "users_processed": 0
                })
            }

        results = []
        total_searches = 0
        archived_count = 0
        
        if not active_configs:
            LOG.info("No user configurations found")
            return {
                "statusCode": 200,
                "body": json.dumps({
                    "message": "No users with active searches",
                    "total_searches": 0,
                    "archived_searches": 0,
                    "availabilities_found": 0,
                    "notifications_sent": notifications_sent,
                    "users_processed": 0
                })
            }
        
        for user_config in active_configs:
            user_id = user_config.get('_user_id', 'unknown')
            has_expired_searches = bool(archive_expired_searches(user_config))

            user_searches = user_config.get('searches', [])
            updated_states = {}
            LOG.debug("Processing %s searches for user %s", len(user_searches), user_id)
            
            for search_config in user_searches:
                if not search_config.get('enabled', True):
                    continue
                
                total_searches += 1
                result = process_search(search_config)
                if result:
                    # Add user context to result
                    result['user_id'] = user_id
                    results.append(result)
                    
                    # Send notifications to this user
                    original_settings = search_availability_settings(search_config)
                    last_state = search_config.get('last_availability_state')
                    notifications_sent += notify_user(result, user_config, search_config, record_check_time=True)
                    new_state = search_config.get('last_availability_state')
                    if last_state != new_state:
                        updated_states[search_config.get('name')] = (original_settings, new_state)

            weekend_search = build_favorite_weekend_search(user_config)
            weekend_state_changed = False
            if weekend_search:
                total_searches += 1
                result = process_search(weekend_search, favorite_weekends=True)
                if result:
                    result['user_id'] = user_id
                    results.append(result)
                    last_state = weekend_search.get('last_availability_state')
                    notifications_sent += notify_user(result, user_config, weekend_search)
                    weekend_state_changed = last_state != weekend_search.get('last_availability_state')

            permit_weekend_states = {}
            for permit_search in build_favorite_permit_weekend_searches(user_config):
                total_searches += 1
                result = process_search(permit_search, favorite_weekends=True)
                if result:
                    result['user_id'] = user_id
                    results.append(result)
                    last_state = permit_search.get('last_availability_state')
                    notifications_sent += notify_user(result, user_config, permit_search)
                    new_state = permit_search.get('last_availability_state')
                    if last_state != new_state:
                        permit_weekend_states[permit_search['permits'][0]] = new_state

            if updated_states or has_expired_searches or weekend_state_changed or permit_weekend_states:
                latest_config = load_user_config(bucket_name, user_id)
                if latest_config is None:
                    continue
                archived = archive_expired_searches(latest_config) if has_expired_searches else []
                searches_changed = False
                for search in latest_config.get('searches', []):
                    name = search.get('name')
                    if name in updated_states and search_availability_settings(search) == updated_states[name][0]:
                        search['last_availability_state'] = updated_states[name][1]
                        searches_changed = True
                if weekend_state_changed and (
                    latest_config.get('favorite_weekend_alerts') == user_config.get('favorite_weekend_alerts')
                    and latest_config.get('favorites') == user_config.get('favorites')
                ):
                    latest_config['favorite_weekend_alerts']['last_availability_state'] = (
                        weekend_search['last_availability_state']
                    )
                else:
                    weekend_state_changed = False
                permit_state_changed = bool(permit_weekend_states) and (
                    latest_config.get('favorite_permit_weekend_alerts') == user_config.get('favorite_permit_weekend_alerts')
                    and latest_config.get('favorite_permits') == user_config.get('favorite_permits')
                )
                if permit_state_changed:
                    settings = latest_config['favorite_permit_weekend_alerts']
                    settings['last_availability_states'] = {**settings.get('last_availability_states', {}),
                                                           **permit_weekend_states}
                if not (searches_changed or archived or weekend_state_changed or permit_state_changed) or not save_user_config(
                    bucket_name, user_id, latest_config
                ):
                    continue
                if archived:
                    archived_count += len(archived)
                    notification_settings = latest_config.get('notification_settings', {})
                    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
                    if bot_token and notification_settings.get('telegram_enabled', True):
                        notifications_sent += notify_archived_searches(bot_token, user_id, archived)
        
        # Summary
        availabilities_found = len([r for r in results if r.get('has_availabilities')])
        users_processed = len(set(r.get('user_id') for r in results if r.get('user_id')))
        
        LOG.info("Processed %s searches across %s users, found availability in %s, sent %s notifications",
                 total_searches, users_processed, availabilities_found, notifications_sent)
        
        return {
            "statusCode": 200,
            "body": json.dumps({
                "message": "Campsite monitoring completed",
                "mode": "multi-user",
                "total_searches": total_searches,
                "archived_searches": archived_count,
                "availabilities_found": availabilities_found,
                "notifications_sent": notifications_sent,
                "users_processed": users_processed,
                "results": results
            })
        }
        
    except Exception as e:
        error_msg = f"Lambda execution failed: {str(e)}"
        LOG.error("%s", error_msg)
        
        return {
            "statusCode": 500,
            "body": json.dumps({
                "error": error_msg,
                "message": "Critical lambda failure"
            })
        }

# AWS Lambda entry point (keeps existing name for compatibility)
def lambda_handler(event, context):
    """AWS Lambda entry point - delegates to campsite_checker_handler"""
    return campsite_checker_handler(event, context)
