#!/usr/bin/env python3
"""
Local testing script for Telegram bot functionality
Run this to test bot commands without deploying to AWS
"""

import json
import os
from datetime import date, timedelta
from unittest.mock import patch

from campsite_handler import lambda_handler as campsite_handler
from telegram_handler import lambda_handler

# Mock data for testing
TEST_USER_ID = "123456789"
TEST_CHAT_ID = "123456789"

def create_test_event(command, user_id=TEST_USER_ID, chat_id=TEST_CHAT_ID):
    """Create a test Telegram webhook event"""
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
        "body": json.dumps({
            "message": {
                "message_id": 1,
                "from": {
                    "id": int(user_id),
                    "is_bot": False,
                    "first_name": "Test",
                    "username": "testuser"
                },
                "chat": {
                    "id": int(chat_id),
                    "first_name": "Test",
                    "username": "testuser",
                    "type": "private"
                },
                "date": 1640995200,
                "text": command
            }
        })
    }

@patch.dict(os.environ, {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "CONFIG_BUCKET": "test-bucket",
    "ALLOWED_TELEGRAM_USER_IDS": TEST_USER_ID,
    "TELEGRAM_WEBHOOK_SECRET": "test-webhook-secret",
})
def test_bot_commands():
    """Test webhook dispatch without using Telegram or S3."""
    start = date.today() + timedelta(days=7)
    end = start + timedelta(days=2)
    config = {"searches": []}
    commands = [
        ("/start", "Welcome to Campsite Bot"),
        ("/list", "You don't have any campsite searches yet"),
        (f'/add "Test Search" {start} {end} 232448', 'Added "Test Search"'),
        ("/add incomplete", "Add New Search"),
        ("/list", "Test Search"),
        ("/unknown", "Unknown Command"),
    ]

    with patch("telegram_handler.load_user_config", return_value=config), \
         patch("telegram_handler.save_user_config", return_value=True) as save_config, \
         patch("telegram_handler.send_telegram_notification") as send_message:
        for command, expected_message in commands:
            send_message.reset_mock()
            response = lambda_handler(create_test_event(command), None)
            assert response == {"statusCode": 200, "body": "OK"}
            send_message.assert_called_once()
            chat_id, message, token = send_message.call_args.args
            assert chat_id == int(TEST_CHAT_ID)
            assert expected_message in message
            assert token == "test-token"

    save_config.assert_called_once_with("test-bucket", int(TEST_USER_ID), config)

def create_sample_user_config():
    """Create a sample user configuration for testing"""
    return {
        "version": "1.0",
        "user_id": TEST_USER_ID,
        "notification_settings": {
            "telegram_enabled": True,
            "pushover_enabled": False,
            "only_notify_on_availability": True,
            "include_search_name_in_notification": True
        },
        "searches": [
            {
                "name": "Yosemite Test",
                "enabled": True,
                "parks": ["232448"],
                "start_date": "2025-07-04",
                "end_date": "2025-07-06",
                "campsite_type": None,
                "campsite_ids": [],
                "nights": 2,
                "weekends_only": False,
                "priority": "high",
                "created_at": "2025-01-15T10:30:00"
            },
            {
                "name": "Joshua Tree Weekend",
                "enabled": False,
                "parks": ["232472"],
                "start_date": "2025-08-15",
                "end_date": "2025-08-17",
                "campsite_type": "STANDARD NONELECTRIC",
                "campsite_ids": [],
                "nights": 2,
                "weekends_only": False,
                "priority": "normal",
                "created_at": "2025-01-15T11:00:00"
            }
        ]
    }

@patch.dict(os.environ, {"CONFIG_BUCKET": "test-bucket"})
def test_multi_user_lambda():
    """The current scheduled handler reports an empty search queue when S3 has no users."""
    with patch("campsite_handler.boto3.client") as client:
        list_objects = client.return_value.list_objects_v2
        list_objects.return_value = {}
        response = campsite_handler({}, None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["total_searches"] == 0
    list_objects.assert_called_once_with(Bucket="test-bucket", Prefix="users/telegram_")


def test_bot_missing_token(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    response = lambda_handler(create_test_event("/start"), None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"]) == {"error": "TELEGRAM_BOT_TOKEN not set"}

def print_sample_user_config():
    """Print a sample user configuration"""
    print("📋 Sample User Configuration:\n")
    config = create_sample_user_config()
    print(json.dumps(config, indent=2))
    print("\nThis would be stored as: s3://your-bucket/users/telegram_123456789.json\n")

def print_deployment_checklist():
    """Print deployment checklist"""
    print("✅ Deployment Checklist:\n")
    checklist = [
        "1. Create Telegram bot with @BotFather",
        "2. Save bot token securely",
        "3. Deploy telegram_handler.py as Lambda function",
        "4. Deploy campsite_handler.py as updated main function",
        "5. Set up API Gateway webhook for Telegram",
        "6. Configure environment variables (TELEGRAM_BOT_TOKEN, CONFIG_BUCKET)",
        "7. Update IAM permissions for S3 access",
        "8. Update EventBridge rule to use multi-user mode",
        "9. Set Telegram webhook URL",
        "10. Test with /start command"
    ]
    
    for item in checklist:
        print(f"   □ {item}")
    
    print("\n📖 See TELEGRAM_BOT_SETUP.md for detailed instructions!")

if __name__ == "__main__":
    print("=" * 60)
    print("🤖 TELEGRAM CAMPSITE BOT - LOCAL TESTING")
    print("=" * 60)
    print()
    
    # Run tests
    test_bot_commands()
    print("-" * 60)
    test_multi_user_lambda()
    print("-" * 60)
    print_sample_user_config()
    print("-" * 60)
    print_deployment_checklist()
    
    print("\n🎉 Testing complete! Ready to deploy your Telegram bot!")
