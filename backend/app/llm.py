"""Model transports for the banking tool loop and evidence extraction."""

import json
from base64 import b64encode
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cached_property
from typing import Protocol

from httpx import RequestError
from openai import APIError, AuthenticationError, OpenAI, OpenAIError

from .bedrock import BedrockRuntime

OPENAI_CREDENTIALS_MESSAGE = "OpenAI API key 缺少或無效，請檢查 .env。"
_OPENAI_AUTH_CODES = {"authentication_error", "invalid_api_key"}
_OPENAI_OUTPUT_TOKENS = 4096  # Responses budgets include reasoning tokens.


class OpenAICredentialsError(RuntimeError):
    pass


class ModelResponseError(ValueError):
    pass


@dataclass
class ToolTurn:
    stop_reason: str | None
    output: list[dict]  # Provider's assistant content for continuation.
    calls: list[dict]  # Tool IDs, names, and raw arguments for the shared loop.


@dataclass(frozen=True)
class ImageInput:
    media_type: str
    content: bytes


ToolHistory = list[tuple[ToolTurn, list[dict]]]


class ModelProvider(Protocol):
    def stream_turn(
        self, model_id: str, messages: list[dict], system: list[dict], tool_config: dict, previous: ToolHistory,
    ) -> Generator[str, None, ToolTurn]: ...

    def structured_json(
        self, model_id: str, system: str, prompt: str, name: str, schema: dict,
        *, image: ImageInput | None = None, temperature: float | None = None,
    ) -> str: ...


class BedrockProvider:
    def __init__(self, runtime: BedrockRuntime) -> None:
        self.runtime = runtime

    def stream_turn(
        self, model_id: str, messages: list[dict], system: list[dict], tool_config: dict, previous: ToolHistory,
    ) -> Generator[str, None, ToolTurn]:
        messages = messages.copy()
        for turn, results in previous:
            messages.extend([
                {"role": "assistant", "content": turn.output},
                {"role": "user", "content": results},
            ])
        response = self.runtime.converse_stream(
            modelId=model_id, messages=messages, system=system, toolConfig=tool_config,
            inferenceConfig={"maxTokens": 1024},
        )
        blocks: dict[int, dict] = {}
        stop_reason = None
        with closing(response["stream"]) as stream:
            for event in stream:
                if "contentBlockStart" in event:
                    start = event["contentBlockStart"]
                    if "toolUse" in start["start"]:
                        blocks[start["contentBlockIndex"]] = {"toolUse": {**start["start"]["toolUse"], "input": ""}}
                elif "contentBlockDelta" in event:
                    delta = event["contentBlockDelta"]
                    index = delta["contentBlockIndex"]
                    change = delta["delta"]
                    if change.get("text"):
                        blocks.setdefault(index, {"text": ""})["text"] += change["text"]
                        yield change["text"]
                    elif "toolUse" in change:
                        blocks[index]["toolUse"]["input"] += change["toolUse"]["input"]
                elif "messageStop" in event:
                    stop_reason = event["messageStop"]["stopReason"]
                elif any(key.endswith("Exception") for key in event):
                    raise ModelResponseError
        output = [blocks[index] for index in sorted(blocks)]
        return ToolTurn(stop_reason, output, [block["toolUse"] for block in output if "toolUse" in block])

    def structured_json(
        self, model_id: str, system: str, prompt: str, name: str, schema: dict,
        *, image: ImageInput | None = None, temperature: float | None = None,
    ) -> str:
        content = [{"text": prompt}]
        if image is not None:
            content.append({"image": {
                "format": image.media_type.removeprefix("image/"), "source": {"bytes": image.content},
            }})
        response = self.runtime.converse(
            modelId=model_id,
            system=[{"text": system}],
            messages=[{"role": "user", "content": content}],
            inferenceConfig={"temperature": temperature if temperature is not None else 0, "maxTokens": 1600},
            outputConfig={"textFormat": {"type": "json_schema", "structure": {"jsonSchema": {
                "name": name, "schema": json.dumps(schema),
            }}}},
        )
        if response["stopReason"] != "end_turn":
            raise ModelResponseError("incomplete semantic extraction")
        blocks = response["output"]["message"]["content"]
        return "".join(block["text"] for block in blocks if "text" in block)


@contextmanager
def _openai_errors():
    try:
        yield
    except AuthenticationError:
        raise OpenAICredentialsError from None
    except APIError as error:
        if error.code in _OPENAI_AUTH_CODES:
            raise OpenAICredentialsError from None
        raise ModelResponseError from None
    except (OpenAIError, RequestError, json.JSONDecodeError):
        raise ModelResponseError from None


class OpenAIProvider:
    def __init__(self, client: OpenAI | None = None) -> None:
        self._client = client

    @cached_property
    def client(self) -> OpenAI:
        if self._client is not None:
            return self._client
        # The SDK loads OPENAI_API_KEY. Delay initialization so health works without it.
        try:
            return OpenAI()
        except OpenAIError as error:
            if str(error).startswith("Missing credentials"):
                raise OpenAICredentialsError from None
            raise ModelResponseError from None

    def stream_turn(
        self, model_id: str, messages: list[dict], system: list[dict], tool_config: dict, previous: ToolHistory,
    ) -> Generator[str, None, ToolTurn]:
        inputs = [
            {"role": message["role"], "content": "\n".join(block["text"] for block in message["content"])}
            for message in messages
        ]
        for turn, results in previous:
            # Replay completed items, including encrypted reasoning and assistant phase.
            inputs.extend(turn.output)
            for block in results:
                result = block["toolResult"]
                inputs.append({
                    "type": "function_call_output", "call_id": result["toolUseId"],
                    "output": json.dumps({key: value for key, value in result.items() if key != "toolUseId"}, ensure_ascii=False),
                })
        tools = [
            {"type": "function", "name": spec["name"], "description": spec["description"],
             "parameters": spec["inputSchema"]["json"], "strict": False}
            for spec in (block["toolSpec"] for block in tool_config["tools"])
        ]
        with _openai_errors():
            with closing(self.client.responses.create(
                model=model_id, instructions="\n\n".join(block["text"] for block in system),
                input=inputs, tools=tools, stream=True, store=False, max_output_tokens=_OPENAI_OUTPUT_TOKENS,
                include=["reasoning.encrypted_content"],
            )) as stream:
                for event in stream:
                    if event.type == "response.output_text.delta" and event.delta:
                        yield event.delta
                    elif event.type == "response.completed":
                        output = event.response.output
                        calls = [
                            {"toolUseId": item.call_id, "name": item.name, "input": item.arguments}
                            for item in output if item.type == "function_call"
                        ]
                        return ToolTurn(
                            "tool_use" if calls else "end_turn", [item.to_dict(exclude_none=True) for item in output], calls,
                        )
                    elif event.type == "error":
                        if event.code in _OPENAI_AUTH_CODES:
                            raise OpenAICredentialsError
                        raise ModelResponseError
                    elif event.type in {"response.failed", "response.incomplete"}:
                        self._check_completed(event.response)
        raise ModelResponseError("OpenAI stream ended before completion")

    @staticmethod
    def _check_completed(response) -> None:
        if response.error and response.error.code in _OPENAI_AUTH_CODES:
            raise OpenAICredentialsError
        if response.status != "completed":
            raise ModelResponseError("OpenAI response did not complete")

    def structured_json(
        self, model_id: str, system: str, prompt: str, name: str, schema: dict,
        *, image: ImageInput | None = None, temperature: float | None = None,
    ) -> str:
        inputs = prompt
        if image is not None:
            encoded = b64encode(image.content).decode("ascii")
            inputs = [{"role": "user", "content": [
                {"type": "input_text", "text": prompt},
                {"type": "input_image", "image_url": f"data:{image.media_type};base64,{encoded}", "detail": "auto"},
            ]}]
        with _openai_errors():
            response = self.client.responses.create(
                model=model_id, instructions=system, input=inputs, store=False,
                max_output_tokens=_OPENAI_OUTPUT_TOKENS,
                text={"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
                # No temperature: OpenAI reasoning models (gpt-6.2-sol) reject it with 400.
                # Strict json_schema output carries the determinism DESIGN 5.7 asks for.
            )
        self._check_completed(response)
        return response.output_text
