# Deploying from GitHub Actions

`.github/workflows/deploy.yml` deploys `campbot` and `campbot-telegram-bot` on every push to `master`, or from **Actions → Deploy Lambdas → Run workflow** (on `master`). It assumes an AWS role through GitHub OIDC, so no AWS keys are stored anywhere.

## One-time setup

Do this **before merging** the workflow; merging triggers the first deploy.

### In AWS (from your desktop)

1. Find the region of the two functions (Lambda console, top right) and switch to it.
2. Note each function's **Runtime** (for example `Python 3.12`) and check that its architecture is `x86_64`, which is what the workflow builds for.
3. Check whether IAM → **Identity providers** already lists `token.actions.githubusercontent.com`.
4. CloudFormation → **Create stack** → upload [`github-actions-oidc.yaml`](github-actions-oidc.yaml). Name it `campbot-github-deploy`. Set `CreateOIDCProvider` to `false` if step 3 found the provider. Acknowledge that it creates IAM resources.

   Or with the CLI:

   ```bash
   aws cloudformation deploy \
     --region YOUR_REGION \
     --stack-name campbot-github-deploy \
     --template-file docs/github-actions-oidc.yaml \
     --capabilities CAPABILITY_IAM \
     --parameter-overrides CreateOIDCProvider=true
   ```

5. Copy `RoleArn` and `Region` from the stack's **Outputs** tab.
6. Find your numeric Telegram user ID. Message [@userinfobot](https://t.me/userinfobot), a third-party bot that replies with it. To avoid third parties, instead open CloudWatch → **Log groups** → `/aws/lambda/campbot-telegram-bot` and find `Received message from user <ID>:` next to a message you sent.
7. Lambda → `campbot-telegram-bot` → **Configuration** → **Environment variables** → **Edit** → add `ALLOWED_TELEGRAM_USER_IDS` with that ID (comma-separated for several people). Keep the existing variables. Once the [allow-list change](https://github.com/n8myton/recreation-gov-campsite-checker/pull/6) is deployed, the bot silently ignores everyone, you included, if this is missing or wrong. Deploys don't change it.
8. API Gateway → the API behind your webhook → add `GET` (or `ANY`) on the same route that already receives the webhook `POST`, with a Lambda proxy integration to `campbot-telegram-bot`. The [Mini App](https://github.com/n8myton/recreation-gov-campsite-checker/pull/8) loads its page with `GET`.
   - REST API: **Resources** → select the webhook resource → **Create method**, then **Deploy API** to the same stage.
   - HTTP API: **Routes** → **Create**, then attach the same Lambda integration (deploy the stage if auto-deploy is off).

   If the route is not the root of the stage (for example `/telegram-webhook`), also add the environment variable `MINI_APP_URL` to `campbot-telegram-bot` with the route's full `https://` URL.
9. Set up the webhook secret, required by the [webhook verification change](https://github.com/n8myton/recreation-gov-campsite-checker/pull/9). Once that is deployed, the bot rejects every request without it.
   - Generate one with `openssl rand -hex 32`.
   - Add it to `campbot-telegram-bot` as the environment variable `TELEGRAM_WEBHOOK_SECRET`, keeping the others.
   - Register the same value with Telegram, using your bot token and current webhook URL:

     ```bash
     curl -X POST "https://api.telegram.org/botYOUR_BOT_TOKEN/setWebhook" \
       -H "Content-Type: application/json" \
       -d '{"url": "YOUR_WEBHOOK_URL", "secret_token": "YOUR_WEBHOOK_SECRET"}'
     ```

### In GitHub

10. **Settings → Actions → General**: make sure Actions are enabled (forks have them off by default).
11. **Settings → Secrets and variables → Actions → Variables** → add repository variables (none are secrets):

   | Name | Value |
   |------|-------|
   | `AWS_ROLE_ARN` | `RoleArn` from step 5 |
   | `AWS_REGION` | `Region` from step 5 |
   | `LAMBDA_PYTHON_VERSION` | version from step 2; only needed if it isn't `3.12` |

12. Make sure `master` contains what you want running: each deploy replaces the code in AWS, including any change you deployed from your desktop but never pushed.
13. Merge, then open the run under **Actions** and read the **Verify deployment** step.
14. Send your bot `/list` to exercise `campbot-telegram-bot`. No reply can mean `ALLOWED_TELEGRAM_USER_IDS` or the webhook secret is wrong.

## What the run checks

- Before deploying: both zips import in a clean environment.
- After deploying: each function is `Active`, its update succeeded and its code hash matches the zip just built.
- It then waits up to 150 seconds for `campbot`'s next scheduled run and fails if the logs since the deploy show import errors, crashes or timeouts.

A function that has not run since the deploy gets a warning, not a failure. This is usual for the Telegram bot. The check never invokes a function, so it sends no messages.

Re-running an older run fails once `master` has moved on. There is no automatic rollback; to roll back, revert the commit on `master`.

## What the role can do

It can update the code of the two functions, read their configuration and read their logs. Only workflows on `master` of this repository can assume it.

Treat write access to `master` as access to those functions: new code runs with their execution role, and their configuration and logs include the Telegram bot token.

## If "Assume AWS role" fails

`Not authorized to perform sts:AssumeRoleWithWebIdentity` means the token's subject didn't match. Repositories created, renamed or transferred recently can use a subject with numeric IDs (`repo:owner@123/name@456:ref:refs/heads/master`). Check **Settings → Actions → OIDC** and update the stack's `GitHubSubject` parameter.
