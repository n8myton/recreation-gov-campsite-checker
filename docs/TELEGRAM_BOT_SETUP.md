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
owner's numeric Telegram user ID. The Mini App API accepts configured
admins and users who redeem an invite. It denies all access when no valid
admin ID is configured.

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
Use the ID at the end of that line. Set this to the owner's ID; every ID
configured here has admin access. Invite other users from **Settings → Invite
a Friend** instead. The bot replies to no one if the admin list is missing,
empty, or contains no valid IDs.

The Telegram Lambda needs read/write access to `access/state.json` and
permission to list that exact prefix for first-time setup. Apply the updated
[`telegram-bot-iam-policy.json`](telegram-bot-iam-policy.json) with your bucket
name. Existing user configurations do not grant access on their own: keep the
owner ID configured and invite non-admin users. Also grant the scheduled
`campbot` Lambda `s3:GetObject` on `access/state.json` so it can skip revoked
users independently of their saved alert settings. Set the same
`ALLOWED_TELEGRAM_USER_IDS` on `campbot` so stale revocation entries don't
exclude current admins. Optionally set
`TELEGRAM_BOT_USERNAME` to the bot's username to avoid the Telegram lookup when
generating invite links.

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

In the Search Manager, open Browse → Permits → Booking reminders to opt in,
change weekend drops, or add and remove target entry dates. You can also use
`/reminders on` and `/reminders off` in a private chat. Release reminders
and favorite permit weekend availability alerts are independent settings.

At 6:55 a.m. Pacific, the bot sends one message per matching permit with the
entry dates and a Recreation.gov registration link for the 7:00 a.m. release.
Watched searches must be enabled and include the entry date, with Friday and
Saturday respected for weekend-only searches. Weekend drops are on by default
after opting in and only apply to favorite permits with Friday or Saturday
entry dates. A target date can be any weekday and is matched against each
upcoming release for that specific permit and entry date. Past targets are
removed automatically.
For six-month windows, the bot matches dates newly inside the rolling horizon
since yesterday, using calendar months clamped to the last valid day.

| Permit | Release reminders |
| --- | --- |
| [Inyo wilderness](https://www.fs.usda.gov/r05/inyo/permits/wilderness-permits) | Six months and 14 days ahead for May 1–November 1 entry dates |
| [Hoover wilderness](https://www.recreation.gov/permits/445856) | Six months and 3 days ahead for June 15–October 15 entry dates |
| [Yosemite wilderness](https://www.nps.gov/yose/planyourvisit/wildfaq.htm) | 7 days ahead; the advance lottery and its 9 a.m. leftovers are not part of the 7 a.m. reminder |
| [Sequoia and Kings Canyon wilderness](https://www.nps.gov/seki/planyourvisit/wilderness_permits.htm) | Six months ahead; in-person walk-ups are not an online release |
| [Mt. Whitney](https://www.fs.usda.gov/r05/inyo/wilderness/mount-whitney) | April 22 post-lottery release for May 1–November 1 entry dates |
| Other permit IDs | Default calendar estimate: six months and 14 days ahead |

These calendar reminders do not check live inventory, cancellations, or
season dates that vary by year or trailhead. Confirm rules for your trip
on the official permit page.

The `campbot` Lambda uses its existing once-per-minute schedule and checks
reminders only during the 6:55 a.m. minute in `America/Los_Angeles`, year-round.
No new EventBridge rule or deploy permissions are needed. The checker uses its
existing `CONFIG_BUCKET` and `TELEGRAM_BOT_TOKEN`; its execution role needs
`s3:PutObject` under `users/permit-release-reminders/` to atomically claim each
Pacific date, Telegram user and permit before sending. Failed or ambiguous
Telegram sends retain the claim to prevent duplicate messages.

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
