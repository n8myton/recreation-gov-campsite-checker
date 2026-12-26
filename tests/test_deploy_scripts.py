import base64
import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = load_script("verify_deploy")
smoke = load_script("smoke_test_packages")

UPDATED = "2026-01-02T03:04:05.678+0000"
UPDATED_MS = 1767323045678

HEALTHY = ["START RequestId: abc Version: $LATEST", "REPORT RequestId: abc Duration: 1 ms"]


@pytest.fixture
def packages(tmp_path):
    for name in verify.FUNCTIONS.values():
        (tmp_path / name).write_bytes(name.encode())
    return tmp_path


def fake_aws(monkeypatch, packages, logs, **overrides):
    calls = []

    def aws(*args):
        calls.append(args)
        if args[:2] == ("lambda", "wait"):
            return ""
        if args[:2] == ("lambda", "get-function-configuration"):
            zip_path = packages / verify.FUNCTIONS[args[3]]
            config = {
                "State": "Active",
                "Update": "Successful",
                "Sha": base64.b64encode(hashlib.sha256(zip_path.read_bytes()).digest()).decode(),
                "Runtime": "python3.12",
                "Handler": "handler.lambda_handler",
                "Modified": UPDATED,
            }
            return json.dumps({**config, **overrides})
        messages = logs[args[3].removeprefix("/aws/lambda/")]
        if isinstance(messages, Exception):
            raise messages
        return json.dumps(messages)

    monkeypatch.setattr(verify, "aws", aws)
    monkeypatch.setenv("VERIFY_LOG_WAIT_SECONDS", "0")
    return calls


def test_healthy_deploy_passes_without_invoking(monkeypatch, packages, capsys):
    calls = fake_aws(monkeypatch, packages, {name: HEALTHY for name in verify.FUNCTIONS})
    assert verify.main(packages) == 0
    assert "::warning::campbot has not run" not in capsys.readouterr().out
    assert not any("invoke" in call for call in calls)


def test_idle_bot_without_log_group_passes_with_warning(monkeypatch, packages, capsys):
    logs = {"campbot": HEALTHY, "campbot-telegram-bot": RuntimeError("ResourceNotFoundException")}
    fake_aws(monkeypatch, packages, logs)
    assert verify.main(packages) == 0
    assert "::warning::campbot-telegram-bot has not run" in capsys.readouterr().out


def test_fatal_log_line_fails_without_printing_it(monkeypatch, packages, capsys):
    line = "[ERROR] Runtime.ImportModuleError: secret-token"
    fake_aws(monkeypatch, packages, {"campbot": HEALTHY + [line], "campbot-telegram-bot": []})
    assert verify.main(packages) == 1
    output = capsys.readouterr().out
    assert "Runtime.ImportModuleError" in output
    assert "secret-token" not in output


@pytest.mark.parametrize("status", ["timeout", "error"])
def test_failed_report_status_fails(monkeypatch, packages, status):
    report = f"REPORT RequestId: abc\tDuration: 3000 ms\tStatus: {status}"
    fake_aws(monkeypatch, packages, {"campbot": [HEALTHY[0], report], "campbot-telegram-bot": []})
    assert verify.main(packages) == 1


def test_status_text_outside_report_lines_is_ignored(monkeypatch, packages):
    logs = {"campbot": HEALTHY + ["search named Status: error"], "campbot-telegram-bot": []}
    fake_aws(monkeypatch, packages, logs)
    assert verify.main(packages) == 0


@pytest.mark.parametrize("override", [{"Sha": "stale"}, {"Update": "Failed"}, {"State": "Failed"}])
def test_bad_function_state_fails(monkeypatch, packages, override):
    fake_aws(monkeypatch, packages, {name: HEALTHY for name in verify.FUNCTIONS}, **override)
    assert verify.main(packages) == 1


def test_errors_are_read_from_the_code_update_onwards(monkeypatch, packages):
    calls = fake_aws(monkeypatch, packages, {name: HEALTHY for name in verify.FUNCTIONS})
    fake = verify.aws
    early_error = "[ERROR] Runtime.ImportModuleError"

    def aws(*args):
        output = fake(*args)
        # Logged just after the update, before the check started.
        if args[0] == "logs" and int(args[5]) <= UPDATED_MS:
            return json.dumps(json.loads(output) + [early_error])
        return output

    monkeypatch.setattr(verify, "aws", aws)
    assert verify.main(packages) == 1
    starts = {int(call[5]) for call in calls if call[0] == "logs"}
    assert UPDATED_MS in starts


def test_log_permission_error_is_not_swallowed(monkeypatch, packages):
    logs = {name: RuntimeError("AccessDeniedException") for name in verify.FUNCTIONS}
    fake_aws(monkeypatch, packages, logs)
    with pytest.raises(RuntimeError):
        verify.main(packages)


def test_report_from_an_earlier_invocation_does_not_count():
    assert verify.completed_invocations(["REPORT RequestId: old Duration: 1 ms"]) == 0


def write_zip(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, source in files.items():
            archive.writestr(name, source)


@pytest.mark.parametrize("camping_available, expected", [(True, 0), (False, 1)])
def test_smoke_test_requires_working_imports(tmp_path, camping_available, expected):
    write_zip(tmp_path / "campsite_checker.zip", {
        "campsite_handler.py": f"CAMPING_AVAILABLE = {camping_available}\ndef lambda_handler(e, c): pass",
    })
    write_zip(tmp_path / "telegram_bot.zip", {"telegram_handler.py": "def lambda_handler(e, c): pass"})
    assert smoke.main(tmp_path) == expected
