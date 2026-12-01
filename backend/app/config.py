import os
from pathlib import Path
from typing import Literal, cast

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_config() -> None:
    load_dotenv(PROJECT_ROOT / ".env")


def project_path(value: str) -> Path:
    return (PROJECT_ROOT / Path(value).expanduser()).resolve()


def ai_mode() -> Literal["offline", "bedrock"]:
    mode = os.getenv("AI_MODE", "offline")
    if mode not in {"offline", "bedrock"}:
        raise ValueError("AI_MODE must be offline or bedrock")
    if mode == "bedrock" and not (os.getenv("AWS_REGION") and os.getenv("BEDROCK_MODEL_ID")):
        raise ValueError("AI_MODE=bedrock requires AWS_REGION and BEDROCK_MODEL_ID")
    return cast(Literal["offline", "bedrock"], mode)
