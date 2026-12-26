#!/usr/bin/env python3
"""
Read-only check of the Lambda functions after a deploy.

Never invokes a function and never prints log lines or environment variables:
both contain the Telegram bot token and user messages.
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

DEPLOYMENT_DIR = Path(__file__).resolve().parent.parent / "deployment"

FUNCTIONS = {
    "campbot": "campsite_checker.zip",
    "campbot-telegram-bot": "telegram_bot.zip",
}
# campbot runs on a schedule; the bot only runs when someone messages it.
SCHEDULED_FUNCTION = "campbot"

FATAL_PATTERNS = (
    "Runtime.ImportModuleError",
    "Runtime.UserCodeSyntaxError",
    "Runtime.HandlerNotFound",
    "Runtime.ExitError",
    "Unable to import module",
    "Task timed out",
    "amping module not available",
    "Lambda execution failed",
    "Error in Telegram bot handler",
)
# Matched only against Lambda's REPORT lines, so user text can't trigger them.
FAILED_REPORT_PATTERNS = ("Status: timeout", "Status: error")


def aws(*args):
    result = subprocess.run(["aws", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def check_code(function_name, zip_path):
    """Return (problems with the deployed code, when it was last updated in epoch ms)."""
    aws("lambda", "wait", "function-updated", "--function-name", function_name)
    config = json.loads(aws(
        "lambda", "get-function-configuration",
        "--function-name", function_name,
        "--query", "{State:State,Update:LastUpdateStatus,Sha:CodeSha256,Runtime:Runtime,Handler:Handler,Modified:LastModified}",
        "--output", "json",
    ))
    print(f"   state={config['State']} update={config['Update']} "
          f"runtime={config['Runtime']} handler={config['Handler']}")

    built_with = f"python{sys.version_info.major}.{sys.version_info.minor}"
    if config["Runtime"] != built_with:
        print(f"::warning::{function_name} runs {config['Runtime']} but was built with {built_with}; "
              "set the LAMBDA_PYTHON_VERSION repository variable")

    problems = []
    if config["State"] != "Active" or config["Update"] != "Successful":
        problems.append("function is not Active with a successful update")
    local_sha = base64.b64encode(hashlib.sha256(zip_path.read_bytes()).digest()).decode()
    if config["Sha"] != local_sha:
        problems.append("deployed code does not match the package built by this run")
    modified = datetime.strptime(config["Modified"], "%Y-%m-%dT%H:%M:%S.%f%z")
    return problems, int(modified.timestamp() * 1000)


def log_messages(function_name, since_ms):
    try:
        output = aws(
            "logs", "filter-log-events",
            "--log-group-name", f"/aws/lambda/{function_name}",
            "--start-time", str(since_ms),
            "--query", "events[].message",
            "--output", "json",
        )
    except RuntimeError as error:
        if "ResourceNotFoundException" in str(error):
            return []
        raise
    return json.loads(output)


def completed_invocations(messages):
    """Count invocations that both started and finished in these messages."""
    def request_ids(prefix):
        return {
            match.group(1)
            for match in (re.match(prefix + r" RequestId: (\S+)", m) for m in messages)
            if match
        }
    return len(request_ids("START") & request_ids("REPORT"))


def main(deployment_dir=DEPLOYMENT_DIR):
    log_wait = int(os.environ.get("VERIFY_LOG_WAIT_SECONDS", "150"))
    problems = {name: [] for name in FUNCTIONS}

    updated_ms = {}
    for name, zip_name in FUNCTIONS.items():
        print(f"🔎 {name}: checking deployed code")
        found, updated_ms[name] = check_code(name, Path(deployment_dir) / zip_name)
        problems[name] += found

    since_ms = int(time.time() * 1000)
    print(f"⏳ Waiting up to {log_wait}s for {SCHEDULED_FUNCTION} to run the new code")
    deadline = time.monotonic() + log_wait
    while not completed_invocations(log_messages(SCHEDULED_FUNCTION, since_ms)):
        if time.monotonic() >= deadline:
            break
        time.sleep(10)

    for name in FUNCTIONS:
        invocations = completed_invocations(log_messages(name, since_ms))
        # Errors count from the update itself, including any logged while waiting for it.
        messages = log_messages(name, updated_ms[name])
        print(f"🔎 {name}: {invocations} completed invocation(s) logged since deploy")
        for pattern in FATAL_PATTERNS:
            count = sum(pattern in message for message in messages)
            if count:
                problems[name].append(f"'{pattern}' appears in {count} log event(s)")
        for pattern in FAILED_REPORT_PATTERNS:
            count = sum(m.startswith("REPORT ") and pattern in m for m in messages)
            if count:
                problems[name].append(f"'{pattern}' appears in {count} REPORT line(s)")
        if not invocations:
            print(f"::warning::{name} has not run since the deploy, so its logs prove nothing yet")

    print()
    for name, found in problems.items():
        if found:
            print(f"::error::{name}: {'; '.join(found)}")
        else:
            print(f"✅ {name}: passed")
    return 1 if any(problems.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
