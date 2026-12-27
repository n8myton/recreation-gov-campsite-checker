# 🤖 Telegram Bot Setup Guide

Quick guide to creating and configuring your Telegram bot for campsite monitoring.

## 📋 Prerequisites

1. A Telegram account
2. AWS Lambda functions deployed (see [DEPLOYMENT.md](DEPLOYMENT.md))
3. AWS CLI configured

## 🤖 Step 1: Create Telegram Bot

1. **Message @BotFather** on Telegram
2. **Send `/newbot`**
3. **Choose a name** (e.g., "Campsite Alert Bot")
4. **Choose a username** (must end in 'bot', e.g., "your_campsite_bot")
5. **Save the bot token** - you'll need this for AWS Lambda

```
Example token: 123456789:ABCdefGHIjklMNOpqrsTUVwxyz
```

⚠️ **Keep this token secret!** Anyone with this token can control your bot.

## 🌐 Step 2: Set Up API Gateway Webhook

Your Telegram bot needs a webhook URL to receive messages. This connects Telegram to your Lambda function.

### Create API Gateway (if not already done)

```bash
# Get your API Gateway URL from AWS Console or CLI
aws apigateway get-rest-apis
```

Your webhook URL will be: `https://YOUR_API_ID.execute-api.REGION.amazonaws.com/prod`

### Enable the Telegram Search Manager

Deploy the Telegram Lambda with `make package-telegram`, then configure
API Gateway to send both `GET` and `POST` on the Mini App URL to the
same Lambda using a proxy integration. Redeploy the API stage after adding
the `GET` route. The page and its API use the same URL, so no separate
web host is required. If the Mini App is not served at the stage root
(for example, a custom domain or a `/telegram-webhook` route), set the
Lambda's `MINI_APP_URL` environment variable to the full public HTTPS URL.

Set the Lambda's `ALLOWED_TELEGRAM_USER_IDS` environment variable to the
owner's numeric Telegram user ID. The Mini App API denies access if the
signed user's ID is not on the comma-separated allowlist, including when
the allowlist is unset or empty.

After deployment, send `/app` to the bot in a private chat and tap **Open
Search Manager**. Set up or edit searches there; availability alerts still
arrive as messages from the bot.

To try the form locally without Telegram or AWS, run
`python3 src/telegram_bot/local_dev_server.py --demo` and visit
`http://127.0.0.1:8080`. The demo uses live campground lookup and stores
sample searches and edits in memory. It does not send alerts.

### Configure Telegram Webhook

Generate a random secret, for example with `openssl rand -hex 32`. Telegram
allows 1–256 characters from `[A-Za-z0-9_-]`. Keep it private and use the same
value for `secret_token` below and for `TELEGRAM_WEBHOOK_SECRET` in Step 3.
API Gateway must forward the `X-Telegram-Bot-Api-Secret-Token` request header
to the Lambda event. The bot returns HTTP 403 if the header is missing or
doesn't match, or if the Lambda secret is unset.

```bash
# Replace YOUR_BOT_TOKEN, YOUR_API_GATEWAY_URL, and YOUR_RANDOM_WEBHOOK_SECRET
curl -X POST "https://api.telegram.org/botYOUR_BOT_TOKEN/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://YOUR_API_GATEWAY_URL", "secret_token": "YOUR_RANDOM_WEBHOOK_SECRET"}'
```

### Verify Webhook

```bash
curl "https://api.telegram.org/botYOUR_BOT_TOKEN/getWebhookInfo"
```

You should see your webhook URL and `pending_update_count: 0`.

## 🔑 Step 3: Set Lambda Environment Variables

Both Lambda functions need the bot token:

Set `ALLOWED_TELEGRAM_USER_IDS` on the `campbot-telegram-bot` Lambda (AWS
Console → **Configuration** → **Environment variables**, or the CLI below).
To find your numeric Telegram user ID, send `/start` to your bot and look
in CloudWatch Logs (`/aws/lambda/campbot-telegram-bot`) for
`Ignoring message from unauthorized Telegram user` at the time you sent it.
Use the ID at the end of that line. For a private bot, set just your ID; to
allow more people, separate their IDs with commas. The bot silently ignores
everyone else and replies to no one if the list is missing, empty, or
contains no valid IDs.

```bash
# For Telegram Bot Lambda
aws lambda update-function-configuration \
  --function-name campbot-telegram-bot \
  --environment Variables='{
    "TELEGRAM_BOT_TOKEN":"YOUR_BOT_TOKEN",
    "CONFIG_BUCKET":"your-s3-bucket-name",
    "ALLOWED_TELEGRAM_USER_IDS":"YOUR_NUMERIC_TELEGRAM_USER_ID",
    "TELEGRAM_WEBHOOK_SECRET":"YOUR_RANDOM_WEBHOOK_SECRET"
  }'

# For Campsite Checker Lambda
aws lambda update-function-configuration \
  --function-name campbot \
  --environment Variables='{
    "TELEGRAM_BOT_TOKEN":"YOUR_BOT_TOKEN",
    "CONFIG_BUCKET":"your-s3-bucket-name"
  }'
```

## ✅ Step 4: Test Your Bot

For direct Lambda tests using the sample events in `test-events/`, add a
`headers` object with `X-Telegram-Bot-Api-Secret-Token` set to the configured
secret. Don't save a real secret in the sample files.

1. **Find your bot** on Telegram (search for the username you created)
2. **Send `/start`** - you should get a welcome message
3. **Try adding a search:**
   ```
   /add "Test Search" 2025-12-01 2025-12-03 232448
   ```
4. **List your searches:**
   ```
   /list
   ```

If you get responses, congratulations! Your bot is working. 🎉

## Permit release reminders

In a private chat, use `/reminders on` to opt in, `/reminders off` to opt out, or
`/reminders` to see your status and favorite permit IDs. Use
`/reminders favorite <permit ID or URL>` and `/reminders unfavorite <permit ID or URL>`
to manage favorites. These are separate from campground favorites.

At 6:55 a.m. Pacific, the bot sends one message per matching permit with the
entry dates and a Recreation.gov registration link for the 7:00 a.m. release.
For the six-month window, it matches dates newly inside the rolling horizon
since yesterday (calendar months, clamped to the last valid day). For the
walk-up window, it matches the date 14 days out. Watched permit searches must
be enabled and include the entry date (with Friday/Saturday respected for
weekend-only searches). Undated favorite permits match both windows without
a date filter, so they can generate reminders daily. These are calendar
reminders, not live inventory checks or guarantees of availability.

The Telegram deployment provisions an EventBridge rule for 13:55 and 14:55 UTC;
the handler accepts only the 6:55 a.m. Pacific occurrence and skips deliveries
at or after 7:00 a.m. The deploy identity needs `events:PutRule`,
`events:PutTargets`, `lambda:AddPermission` and `lambda:GetFunctionConfiguration`
in addition to the usual update permission. The bot uses its existing S3
`s3:PutObject` access under `users/` to atomically claim each Pacific date,
Telegram user and permit before sending. Failed or ambiguous Telegram sends
retain the claim to prevent duplicate messages.

## 🔧 IAM Permissions

Your Lambda execution role needs these permissions:

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject",
                "s3:PutObject",
                "s3:ListBucket"
            ],
            "Resource": [
                "arn:aws:s3:::your-config-bucket/*",
                "arn:aws:s3:::your-config-bucket"
            ]
        },
        {
            "Effect": "Allow",
            "Action": ["lambda:InvokeFunction"],
            "Resource": "arn:aws:lambda:*:*:function:campbot"
        },
        {
            "Effect": "Allow",
            "Action": [
                "logs:CreateLogGroup",
                "logs:CreateLogStream",
                "logs:PutLogEvents"
            ],
            "Resource": "arn:aws:logs:*:*:*"
        }
    ]
}
```

Also add API Gateway permission to invoke your bot Lambda:

```bash
aws lambda add-permission \
  --function-name campbot-telegram-bot \
  --statement-id apigateway-invoke \
  --action lambda:InvokeFunction \
  --principal apigateway.amazonaws.com
```

## 🐛 Troubleshooting

### Bot not responding
- Check webhook is set correctly: `curl https://api.telegram.org/botYOUR_TOKEN/getWebhookInfo`
- Verify API Gateway URL is correct and deployed
- Check CloudWatch logs for errors: `/aws/lambda/campbot-telegram-bot`

### "Invalid bot token" error
- Double-check you copied the entire token from BotFather
- Make sure token is set in Lambda environment variables

### Commands work but no scheduled checks
- Verify EventBridge rule is enabled
- Check Campsite Checker Lambda has correct environment variables
- Look at CloudWatch logs: `/aws/lambda/campbot`

## 🎯 Available Commands

Once set up, users can use these commands:

- `/start` - Welcome message and help
- `/add "Name" YYYY-MM-DD YYYY-MM-DD park_id` - Add a search
- `/list` - Show active searches
- `/toggle <name>` - Enable/disable a search
- `/delete <name>` - Remove a search
- `/deleteall` - Remove all searches
- `/check` - Manually check all searches now
- `/help` - Show help message

## 📱 User Experience

After setup:
1. Users find your bot on Telegram
2. They send `/start` to begin
3. They add searches with `/add`
4. Bot checks automatically every 5 minutes (30 for months further out), paused 11pm-6am Pacific
5. Users get notified when campsites are found

No AWS knowledge required for users! 🎉
