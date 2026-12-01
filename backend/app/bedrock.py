import os
import threading
from typing import Any

from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError

from .aws import AWS_CONFIG, CREDENTIAL_ERROR_CODES, REFRESH_HINT, WorkshopCredentialsError, credentials_file, workshop_session


class BedrockRuntime:
    """bedrock-runtime client that picks up a refreshed credentials file without restarting the server."""

    def __init__(self, region: str | None = None) -> None:
        self._region = region or os.getenv("AWS_REGION")
        self._lock = threading.Lock()
        self._client = None
        self._file_stamp: tuple[int, int] | None = None

    def _current_client(self):
        path = credentials_file()
        try:
            stat = path.stat()
        except FileNotFoundError:
            raise WorkshopCredentialsError(f"找不到 {path}。{REFRESH_HINT}") from None
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._client is None or stamp != self._file_stamp:
                self._client = workshop_session(self._region).client("bedrock-runtime", config=AWS_CONFIG)
                self._file_stamp = stamp
            return self._client

    def _call(self, operation: str, **kwargs: Any) -> dict:
        try:
            return getattr(self._current_client(), operation)(**kwargs)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in CREDENTIAL_ERROR_CODES:
                raise WorkshopCredentialsError(f"AWS 憑證無效或已過期（{code}）。{REFRESH_HINT}") from error
            raise
        except (NoCredentialsError, PartialCredentialsError) as error:
            raise WorkshopCredentialsError(f"憑證檔缺少欄位。{REFRESH_HINT}") from error

    def converse(self, **kwargs: Any) -> dict:
        return self._call("converse", **kwargs)

    def converse_stream(self, **kwargs: Any) -> dict:
        return self._call("converse_stream", **kwargs)
