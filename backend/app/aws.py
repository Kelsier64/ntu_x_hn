import os
from pathlib import Path

import boto3
import botocore.session
from botocore.config import Config

from .config import project_path

AWS_CONFIG = Config(connect_timeout=6, read_timeout=90, retries={"total_max_attempts": 1})

# Codes AWS returns when the short-lived workshop keys have expired or were pasted wrong.
CREDENTIAL_ERROR_CODES = {
    "ExpiredToken",
    "ExpiredTokenException",
    "RequestExpired",
    "InvalidClientTokenId",
    "UnrecognizedClientException",
}
REFRESH_HINT = "從 Workshop Studio 複製新的 AWS CLI 憑證，然後執行 python -m app.refresh_credentials"


class WorkshopCredentialsError(RuntimeError):
    pass


def credentials_file() -> Path:
    return project_path(os.getenv("AWS_SHARED_CREDENTIALS_FILE", ".aws-local/credentials"))


def profile_name() -> str:
    return os.getenv("AWS_PROFILE", "ntu-hn-workshop")


def workshop_session(region: str) -> boto3.Session:
    """Session that only reads the project's credentials file, never personal profiles or instance metadata."""
    path = credentials_file()
    if not path.is_file():
        raise WorkshopCredentialsError(f"找不到 {path}。{REFRESH_HINT}")
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    core = botocore.session.Session(profile=profile_name())
    core.set_config_variable("credentials_file", str(path))
    core.set_config_variable("config_file", str(path.with_name("config")))  # Absent file keeps ~/.aws/config out.
    return boto3.Session(botocore_session=core, region_name=region)
