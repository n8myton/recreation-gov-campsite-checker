#!/usr/bin/env python3
"""
Simple Telegram Bot Integration Test
Tests core functionality with your actual bot token
"""

import json
import os
import urllib.request
import urllib.parse
from unittest.mock import patch

from telegram_handler import parse_park_input

def check_telegram_api_directly():
    """Test sending a message directly via Telegram API"""
    print("🧪 TESTING DIRECT TELEGRAM API")
    print("=" * 40)
    
    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        print("❌ TELEGRAM_BOT_TOKEN not found!")
        return False
    
    # First, get bot info
    try:
        url = f"https://api.telegram.org/bot{bot_token}/getMe"
        with urllib.request.urlopen(url) as response:
            result = json.loads(response.read().decode())
        
        if result.get('ok'):
            bot_info = result['result']
            print(f"✅ Bot: @{bot_info.get('username', 'Unknown')}")
            print(f"✅ ID: {bot_info.get('id', 'Unknown')}")
        else:
            print(f"❌ Bot info error: {result.get('description', 'Unknown')}")
            return False
            
    except Exception as e:
        print(f"❌ Error getting bot info: {e}")
        return False
    
    # Test sending a message (you'll need to provide a chat_id)
    print("\n📱 To test sending messages, you need a chat_id.")
    print("   1. Message your bot on Telegram")
    print("   2. Use Telegram's getUpdates API to fetch your latest messages")
    print("   3. Look for your chat_id in the response")
    print("   4. Or just run the interactive test below with a dummy chat_id")
    
    return True

def test_telegram_api_directly(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    with patch("urllib.request.urlopen") as urlopen:
        urlopen.return_value.__enter__.return_value.read.return_value = (
            b'{"ok": true, "result": {"username": "test_bot", "id": 1}}'
        )
        assert check_telegram_api_directly()

    urlopen.assert_called_once_with("https://api.telegram.org/bottest-token/getMe")


def test_parse_park_input():
    assert parse_park_input("232448") == "232448"
    assert parse_park_input("yosemite valley") is None
    assert parse_park_input("https://www.recreation.gov/camping/campgrounds/232448") == "232448"

def create_simple_telegram_test():
    """Create a simple way to test Telegram messages"""
    print("\n🤖 SIMPLE TELEGRAM MESSAGE TEST")
    print("=" * 40)
    
    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        print("❌ No bot token found")
        return
    
    print("To test your bot with real messages:")
    print("1. Open Telegram and find your bot: @desertcampbot")
    print("2. Send /start to your bot")
    print("3. Check if you receive a welcome message")
    print()
    print("If the bot doesn't respond, check:")
    print("   • Bot token is correct")
    print("   • Bot is not blocked")
    print("   • No webhook is interfering")
    print()
    print("🔧 Manual API test:")
    
    try:
        # Test a simple API call
        test_message = "🤖 Test message from local development!"
        test_chat_id = input("Enter your Telegram chat ID (or 'skip'): ").strip()
        
        if test_chat_id and test_chat_id != 'skip':
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            
            data = urllib.parse.urlencode({
                "chat_id": test_chat_id,
                "text": test_message,
                "parse_mode": "Markdown"
            }).encode()
            
            req = urllib.request.Request(url, data=data)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode())
            
            if result.get('ok'):
                print(f"✅ Test message sent successfully!")
                print(f"   Message ID: {result['result']['message_id']}")
            else:
                print(f"❌ Failed to send message: {result.get('description', 'Unknown error')}")
        else:
            print("⏭️  Skipped manual message test")
            
    except Exception as e:
        print(f"❌ Error in manual test: {e}")

if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    print("🤖 TELEGRAM BOT - SIMPLE INTEGRATION TEST")
    print("=" * 50)
    
    # Test basic API connectivity
    if check_telegram_api_directly():
        # Test core bot logic
        test_parse_park_input()
        
        # Offer simple message test
        create_simple_telegram_test()
    
    print("\n🎉 Testing complete!")
    print("\n💡 If the core logic tests passed, your bot is ready!")
    print("📖 Deploy following TELEGRAM_BOT_SETUP.md for full functionality")
