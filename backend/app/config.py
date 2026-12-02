import os
from pathlib import Path
from typing import Literal, cast

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
AIMode = Literal["offline", "bedrock", "openai"]
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"


def load_config() -> None:
    load_dotenv(PROJECT_ROOT / ".env")


def project_path(value: str) -> Path:
    return (PROJECT_ROOT / Path(value).expanduser()).resolve()


def ai_mode() -> AIMode:
    mode = os.getenv("AI_MODE", "openai")
    if mode not in {"offline", "bedrock", "openai"}:
        raise ValueError("AI_MODE must be offline, bedrock or openai")
    if mode == "bedrock" and not (os.getenv("AWS_REGION") and os.getenv("BEDROCK_MODEL_ID")):
        raise ValueError("AI_MODE=bedrock requires AWS_REGION and BEDROCK_MODEL_ID")
    return cast(AIMode, mode)


def model_id_for(mode: AIMode) -> str:
    if mode == "openai":
        return os.getenv("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
    return os.getenv("BEDROCK_MODEL_ID", "") if mode == "bedrock" else ""
