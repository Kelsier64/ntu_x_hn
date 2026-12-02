"""Mask potential credentials and account identifiers in external text."""

import re

ACCOUNT_NUMBER = re.compile(r"(?<![0-9])[0-9]{8,}(?![0-9])")
VERIFICATION_CODE = re.compile(
    r"(?i)(?:\bOTP\b|驗證碼|認證碼|一次性密碼)[^\d\n。！？!?]{0,16}\d(?:[ -]?\d){3,7}(?!\d)"
)
CODE_ONLY = re.compile(r"\s*\d(?:[ -]?\d){3,7}\s*")


def redact_text(value: str) -> str:
    return ACCOUNT_NUMBER.sub("〔帳號已遮蔽〕", VERIFICATION_CODE.sub("〔驗證碼已遮蔽〕", value))


def external_text(source: str, value: str) -> dict[str, str]:
    return {"role": "external", "source": source, "text": redact_text(value)}
