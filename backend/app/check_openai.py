"""Verify the configured OpenAI model with three synthetic Responses calls."""

import json
import sys
from collections.abc import Callable

from .config import load_config, model_id_for
from .llm import OPENAI_CREDENTIALS_MESSAGE, OpenAICredentialsError, OpenAIProvider, ToolHistory

_SCHEMA = {
    "type": "object",
    "properties": {"environment": {"type": "string"}},
    "required": ["environment"],
    "additionalProperties": False,
}


def _check(name: str, operation: Callable[[], bool]) -> bool:
    try:
        passed = operation()
    except OpenAICredentialsError:
        print(f"{name}: FAIL ({OPENAI_CREDENTIALS_MESSAGE})")
        return False
    except ValueError:
        passed = False
    print(f"{name}: {'PASS' if passed else 'FAIL'}")
    return passed


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_config()
    model = model_id_for("openai")
    print(f"OpenAI model: {model}")
    provider = OpenAIProvider()
    history: ToolHistory = []
    system = [{"text": "Run a synthetic environment check. After the ping tool returns, reply only READY."}]
    messages = [{"role": "user", "content": [{"text": "Call ping once with no arguments, then reply READY."}]}]
    tools = {"tools": [{"toolSpec": {
        "name": "ping", "description": "Returns a fixed synthetic status.",
        "inputSchema": {"json": {"type": "object", "properties": {}, "additionalProperties": False}},
    }}]}

    def tool_call() -> bool:
        def collect():
            turn = yield from provider.stream_turn(model, messages, system, tools, [])
            if len(turn.calls) != 1:
                return
            call = turn.calls[0]
            if call["name"] == "ping" and json.loads(call["input"]) == {}:
                history.append((turn, [{"toolResult": {
                    "toolUseId": call["toolUseId"], "content": [{"json": {"status": "ready"}}],
                }}]))

        list(collect())
        return bool(history)

    def streamed_reply() -> bool:
        prompt = messages if history else [{"role": "user", "content": [{"text": "Reply only READY."}]}]
        pieces = provider.stream_turn(model, prompt, system, {"tools": []}, history)
        return "".join(pieces).strip() == "READY"

    def structured_json() -> bool:
        result = provider.structured_json(model, "Return JSON.", "Set environment to demo.", "environment_check", _SCHEMA)
        return json.loads(result) == {"environment": "demo"}

    return 0 if all([
        _check("Function tool call", tool_call),
        _check("Streamed reply", streamed_reply),
        _check("Structured JSON", structured_json),
    ]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
