#!/usr/bin/env python3
"""Import each built Lambda zip in isolation. Needs boto3, as the Lambda runtime does."""

import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

DEPLOYMENT_DIR = Path(__file__).resolve().parent.parent / "deployment"

PACKAGES = {
    "campsite_checker.zip": (
        "import campsite_handler as h; assert callable(h.lambda_handler); "
        "assert h.CAMPING_AVAILABLE, 'camping module failed to import'"
    ),
    "telegram_bot.zip": "import telegram_handler as h; assert callable(h.lambda_handler)",
}


def smoke_test(zip_path, check):
    with tempfile.TemporaryDirectory() as build_dir:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(build_dir)
        code = f"import sys; sys.path.insert(0, {build_dir!r}); {check}"
        return subprocess.run([sys.executable, "-I", "-c", code], cwd=build_dir).returncode == 0


def main(deployment_dir=DEPLOYMENT_DIR):
    failed = False
    for name, check in PACKAGES.items():
        passed = smoke_test(Path(deployment_dir) / name, check)
        print(f"{'✅' if passed else '❌'} {name} {'imports' if passed else 'failed to import'}")
        failed = failed or not passed
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
