import argparse
import json
import os
import struct
import sys
import zlib
from collections.abc import Callable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import load_config, project_path

AWS_CONFIG = Config(connect_timeout=6, read_timeout=90, retries={"total_max_attempts": 1})
RESULT_SCHEMA = {
    "type": "object",
    "properties": {"environment": {"type": "string"}},
    "required": ["environment"],
    "additionalProperties": False,
}


def check(name: str, operation: Callable[[], None]) -> bool:
    try:
        operation()
    except ClientError as error:
        print(f"{name}: AWS error {error.response['Error']['Code']}")
        return False
    except RuntimeError as error:
        print(f"{name}: {error}")
        return False
    except (BotoCoreError, ValueError) as error:
        print(f"{name}: {type(error).__name__}")
        return False
    print(f"{name}: OK")
    return True


def show_catalog(bedrock) -> None:
    for model in bedrock.list_foundation_models()["modelSummaries"]:
        if model["providerName"] in {"Anthropic", "Amazon"} and "TEXT" in model["outputModalities"]:
            print(f"  {model['modelId']} inputs={','.join(model['inputModalities'])} "
                  f"streaming={model.get('responseStreamingSupported', False)}")


def show_profiles(bedrock) -> None:
    pages = bedrock.get_paginator("list_inference_profiles").paginate(typeEquals="SYSTEM_DEFINED")
    for page in pages:
        for profile in page["inferenceProfileSummaries"]:
            profile_id = profile["inferenceProfileId"]
            if ".anthropic.claude" in profile_id or ".amazon.nova" in profile_id:
                print(f"  {profile_id} status={profile['status']}")


def show_model_availability(bedrock, model_id: str) -> None:
    details = bedrock.get_foundation_model_availability(modelId=model_id)
    print("  " + json.dumps({
        "agreement": details.get("agreementAvailability", {}).get("status"),
        "authorization": details.get("authorizationStatus"),
        "entitlement": details.get("entitlementAvailability"),
        "region": details.get("regionAvailability"),
    }))


def synthetic_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    blue_row = b"\x00" + b"\x00\x00\xff" * 64  # Filter byte followed by RGB pixels.
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(blue_row * 64)) + chunk(b"IEND", b""))


def run_inference_checks(runtime, model_id: str) -> bool:
    def request(prompt: str, *content: dict) -> dict:
        return {
            "modelId": model_id,
            "messages": [{"role": "user", "content": [*content, {"text": prompt}]}],
            "inferenceConfig": {"maxTokens": 128, "temperature": 0},
        }

    def response_text(result: dict) -> str:
        return "".join(block.get("text", "") for block in result["output"]["message"]["content"])

    def check_stream() -> None:
        stream = runtime.converse_stream(**request("Reply with the single word READY."))["stream"]
        try:
            text_parts = []
            stop_reason = None
            for event in stream:
                text_parts.append(event.get("contentBlockDelta", {}).get("delta", {}).get("text", ""))
                if "messageStop" in event:
                    stop_reason = event["messageStop"]["stopReason"]
            if stop_reason != "end_turn" or "ready" not in "".join(text_parts).casefold():
                raise RuntimeError("stream did not return the expected result")
        finally:
            stream.close()

    def check_tool() -> None:
        tool_config = {"tools": [{"toolSpec": {
            "name": "ping",
            "description": "Returns a fixed synthetic status for an environment check.",
            "inputSchema": {"json": {"type": "object", "properties": {}, "additionalProperties": False}},
        }}]}
        result = runtime.converse(**request("Call the ping tool now with no arguments."), toolConfig=tool_config)
        blocks = result["output"]["message"]["content"]
        if not any(block.get("toolUse", {}).get("name") == "ping" for block in blocks):
            raise RuntimeError("model did not request the synthetic tool")

    def check_structured() -> None:
        result = runtime.converse(
            **request("Set the environment property to demo."),
            outputConfig={"textFormat": {
                "type": "json_schema",
                "structure": {"jsonSchema": {"name": "environment_check", "schema": json.dumps(RESULT_SCHEMA)}},
            }},
        )
        if json.loads(response_text(result)) != {"environment": "demo"}:
            raise RuntimeError("model returned unexpected JSON")

    def check_image() -> None:
        image = {"image": {"format": "png", "source": {"bytes": synthetic_png()}}}
        result = runtime.converse(**request("Name the dominant color in English in one word.", image))
        if "blue" not in response_text(result).casefold():
            raise RuntimeError("model did not describe the synthetic image")

    return all([
        check("Converse image", check_image),
        check("Converse tool use", check_tool),
        check("ConverseStream", check_stream),
        check("Converse structured output", check_structured),
    ])


def main() -> int:
    load_config()
    parser = argparse.ArgumentParser(description="Verify the competition account without creating AWS resources.")
    parser.add_argument("--region", default=os.getenv("AWS_REGION"))
    parser.add_argument("--account", default=os.getenv("AWS_WORKSHOP_ACCOUNT_ID"))
    parser.add_argument("--model", default=os.getenv("BEDROCK_MODEL_ID"), help="Model or inference profile ID.")
    parser.add_argument("--foundation-model", help="Foundation model ID for the optional availability query.")
    parser.add_argument("--services", action="store_true", help="Check read access to optional services.")
    parser.add_argument("--invoke", action="store_true", help="Make four small Bedrock calls with synthetic inputs.")
    args = parser.parse_args()

    if not args.region:
        parser.error("Set AWS_REGION from Workshop Studio or pass --region.")
    if args.invoke and not (args.model and args.account):
        parser.error("--invoke needs a verified workshop account ID and model ID.")

    credentials_file = project_path(os.getenv("AWS_SHARED_CREDENTIALS_FILE", ".aws-local/credentials"))
    if not credentials_file.is_file():
        parser.error("Workshop credentials file is missing. See README.md.")
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials_file)
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    profile = os.getenv("AWS_PROFILE", "ntu-hn-workshop")

    def verify_identity() -> None:
        nonlocal session
        session = boto3.Session(profile_name=profile, region_name=args.region)
        credentials = session.get_credentials()
        if not credentials or credentials.method != "shared-credentials-file" or not credentials.token:
            raise RuntimeError("expected temporary workshop credentials in the local profile")
        identity = session.client("sts", config=AWS_CONFIG).get_caller_identity()
        account_id = identity["Account"]
        if args.account and args.account != account_id:
            raise RuntimeError("AWS account differs from the expected workshop account")
        print(f"  Region {args.region}, account ending in {account_id[-4:]}")

    session = None
    if not check("STS identity", verify_identity):
        return 1

    bedrock = session.client("bedrock", config=AWS_CONFIG)
    results = [
        check("Bedrock model catalog", lambda: show_catalog(bedrock)),
        check("Bedrock system inference profiles", lambda: show_profiles(bedrock)),
    ]
    if args.foundation_model:
        results.append(check("Bedrock model availability", lambda: show_model_availability(bedrock, args.foundation_model)))
    if args.services:
        services = [
            ("Bedrock Knowledge Bases", "bedrock-agent", "list_knowledge_bases", {"maxResults": 1}),
            ("Bedrock Guardrails", "bedrock", "list_guardrails", {"maxResults": 1}),
            ("Transcribe batch job listing", "transcribe", "list_transcription_jobs", {"MaxResults": 1}),
            ("Polly Mandarin voice listing", "polly", "describe_voices", {"LanguageCode": "cmn-CN"}),
            ("App Runner service listing", "apprunner", "list_services", {"MaxResults": 1}),
            ("EC2 VPC listing", "ec2", "describe_vpcs", {"MaxResults": 5}),
        ]
        for label, service, operation, parameters in services:
            results.append(check(label, lambda: getattr(session.client(service, config=AWS_CONFIG), operation)(**parameters)))
    if args.invoke:
        runtime = session.client("bedrock-runtime", config=AWS_CONFIG)
        results.append(run_inference_checks(runtime, args.model))

    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
