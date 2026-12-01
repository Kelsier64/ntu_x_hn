"""Write Workshop Studio credentials from the clipboard into the project profile after checking them with STS.

Accepts any format Workshop Studio shows: an INI block ([default] ...), bash `export` lines,
PowerShell `$Env:` lines, Windows `set` lines, or JSON with AccessKeyId / SecretAccessKey / SessionToken.
"""
import argparse
import configparser
import os
import re
import subprocess
import sys
from pathlib import Path

import botocore.session
from botocore.exceptions import BotoCoreError, ClientError

from .aws import AWS_CONFIG, credentials_file, profile_name
from .config import load_config

FIELDS = {
    "aws_access_key_id": "aws_access_key_id|AccessKeyId",
    "aws_secret_access_key": "aws_secret_access_key|SecretAccessKey",
    "aws_session_token": "aws_session_token|SessionToken",
}
VALUE = r"""\b(?:{names})\b["']?\s*[:=]\s*["']?([A-Za-z0-9/+=]+)"""
REGION = re.compile(r"""\bAWS_(?:DEFAULT_)?REGION\b["']?\s*[:=]\s*["']?([a-z]{2}(?:-[a-z]+)+-\d)""", re.IGNORECASE)


def read_clipboard() -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    return result.stdout


def parse(text: str) -> tuple[dict[str, str], str | None]:
    values = {}
    for key, names in FIELDS.items():
        match = re.search(VALUE.format(names=names), text, re.IGNORECASE)
        if match:
            values[key] = match.group(1)
    missing = [key for key in FIELDS if key not in values]
    if missing:
        raise ValueError(f"貼上的內容缺少 {', '.join(missing)}。請在 Workshop Studio 複製完整的 AWS CLI 憑證。")
    region = REGION.search(text)
    return values, region.group(1) if region else None


def verify(values: dict[str, str], region: str) -> str:
    # Stop AWS_PROFILE from .env selecting a profile that may not exist yet; the keys are passed explicitly.
    core = botocore.session.Session(session_vars={"profile": (None, None, None, None)})
    core.set_credentials(values["aws_access_key_id"], values["aws_secret_access_key"], values["aws_session_token"])
    sts = core.create_client("sts", region_name=region, config=AWS_CONFIG)
    return sts.get_caller_identity()["Account"]


def write_profile(path: Path, profile: str, values: dict[str, str]) -> None:
    config = configparser.ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8")  # Keeps any other profiles in the file.
    config[profile] = values
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        config.write(handle)
    os.replace(temporary, path)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # Piped output on Windows defaults to cp1252.
    load_config()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stdin", action="store_true", help="Read the pasted credentials from stdin instead of the clipboard.")
    parser.add_argument("--output", type=Path, help="Credentials file to write. Defaults to AWS_SHARED_CREDENTIALS_FILE.")
    args = parser.parse_args()

    region = os.getenv("AWS_REGION")
    expected_account = os.getenv("AWS_WORKSHOP_ACCOUNT_ID")
    if not region:
        parser.error("Set AWS_REGION in .env first.")

    try:
        text = sys.stdin.read() if args.stdin else read_clipboard()
        values, pasted_region = parse(text)
    except (ValueError, subprocess.CalledProcessError, OSError) as error:
        print(f"沒有寫入：{error}")
        return 1
    if pasted_region and pasted_region != region:
        print(f"注意：貼上的內容顯示 Region {pasted_region}，.env 是 {region}。以 .env 為準進行檢查。")

    try:
        account = verify(values, region)
    except ClientError as error:
        print(f"沒有寫入：STS 拒絕這組憑證（{error.response['Error']['Code']}）。請重新複製。")
        return 1
    except BotoCoreError as error:
        print(f"沒有寫入：無法連線 STS（{type(error).__name__}）。")
        return 1
    if expected_account and account != expected_account:
        print(f"沒有寫入：這組憑證屬於結尾 {account[-4:]} 的帳號，不是 .env 設定的 Workshop 帳號。")
        return 1

    path = args.output.resolve() if args.output else credentials_file()
    write_profile(path, profile_name(), values)
    print(f"已更新 [{profile_name()}]，帳號結尾 {account[-4:]}，Region {region}。執行中的後端會在下次呼叫時自動改用新憑證。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
