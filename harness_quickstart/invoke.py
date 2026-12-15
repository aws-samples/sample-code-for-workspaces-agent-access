#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Send a task to the deployed harness and stream the agent's reply.

Usage:
    python3 invoke.py --harness-arn <arn> "Open Notepad and type Hello World"
    python3 invoke.py --harness-arn <arn> --session-id <id> "Now save the file"

Per-call overrides (the deployed harness is unchanged):
    --skill NAME          Add a WorkSpaces skill from the Agent Toolkit for AWS, e.g.
                          amazon-workspaces-agent-access. Repeatable.
    --skill-source git    Fetch the skill from GitHub instead of the bundled AWS Skills catalog.
    --allowed-tool SEL    Replace the harness allowedTools for this call. Repeatable.
"""

import argparse
import json
import uuid

import boto3

SKILL_PREFIX = "specialized-skills/end-user-computing-skills"
SKILL_REPO = "https://github.com/aws/agent-toolkit-for-aws"


def build_skills(names: list[str], source: str) -> list[dict]:
    if source == "aws":
        return [{"awsSkills": {"paths": [f"{SKILL_PREFIX}/{n}" for n in names]}}]
    return [{"git": {"url": SKILL_REPO, "path": f"skills/{SKILL_PREFIX}/{n}"}} for n in names]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("prompt")
    p.add_argument("--harness-arn", required=True)
    p.add_argument("--session-id", help="Reuse to continue a conversation (min 33 chars)")
    p.add_argument("--skill", action="append", default=[], metavar="NAME")
    p.add_argument("--skill-source", choices=("aws", "git"), default="aws")
    p.add_argument("--allowed-tool", action="append", default=[], metavar="SELECTOR")
    args = p.parse_args()

    region = args.harness_arn.split(":")[3]
    session_id = args.session_id or str(uuid.uuid4())
    client = boto3.client("bedrock-agentcore", region_name=region)

    overrides = {}
    if args.skill:
        overrides["skills"] = build_skills(args.skill, args.skill_source)
    if args.allowed_tool:
        overrides["allowedTools"] = args.allowed_tool

    print(f"session: {session_id}")
    if overrides:
        print(f"overrides: {json.dumps(overrides)}")
    print()

    response = client.invoke_harness(
        harnessArn=args.harness_arn,
        runtimeSessionId=session_id,
        messages=[{"role": "user", "content": [{"text": args.prompt}]}],
        **overrides,
    )

    tool_calls = {}  # contentBlockIndex -> [name, streamed input]
    for event in response["stream"]:
        if "contentBlockStart" in event:
            start = event["contentBlockStart"]
            tool = start.get("start", {}).get("toolUse")
            if tool:
                tool_calls[start.get("contentBlockIndex")] = [tool.get("name"), ""]
        elif "contentBlockDelta" in event:
            block = event["contentBlockDelta"]
            delta = block.get("delta", {})
            index = block.get("contentBlockIndex")
            if "toolUse" in delta and index in tool_calls:
                tool_calls[index][1] += delta["toolUse"].get("input", "")
            elif delta.get("text"):
                print(delta["text"], end="", flush=True)
        elif "contentBlockStop" in event:
            call = tool_calls.pop(event["contentBlockStop"].get("contentBlockIndex"), None)
            if call:
                name, tool_input = call
                print(f"\n[tool] {name} {tool_input[:200]}", flush=True)
        elif "messageStop" in event and event["messageStop"].get("stopReason") not in ("tool_use", "tool_result"):
            print(f"\n\n[stop] {event['messageStop'].get('stopReason')}")
        elif "runtimeClientError" in event:
            print(f"\n[error] {event['runtimeClientError'].get('message')}")


if __name__ == "__main__":
    main()
