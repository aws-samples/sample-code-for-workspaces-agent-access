#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import os

import aws_cdk as cdk

from stack import AgentAccessHarnessStack

app = cdk.App()
ctx = app.node.try_get_context


def list_ctx(key: str) -> list[str]:
    """A list in cdk.json, or a comma-separated string from `-c key=a,b` (`-c key=` clears it)."""
    value = ctx(key) or []
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    return value


def bool_ctx(key: str, default: bool) -> bool:
    """A JSON boolean in cdk.json, or `true`/`false` from `-c key=...`."""
    value = ctx(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if str(value).lower() in ("true", "false"):
        return str(value).lower() == "true"
    raise ValueError(f"{key} must be true or false, got {value!r}")


def int_ctx(key: str, default: int) -> int:
    """A JSON number in cdk.json, or digits from `-c key=...`."""
    value = ctx(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{key} must be a whole number, got {value!r}") from None


# No default Region, and no fallback to the CLI profile's: every resource lands where you choose.
region = (ctx("region") or "").strip()
if not region:
    raise ValueError(
        "Set the Region with -c region=<region> or in cdk.json. It must have both "
        "AgentCore Harness and agent access, for example us-east-2."
    )

AgentAccessHarnessStack(
    app,
    "WorkSpacesAgentAccessHarness",
    # The tracking identifier in parentheses counts deployments of this sample. Keep it when you edit the text.
    description="Amazon WorkSpaces Applications agent access quick start (uksb-ph2cauvnn5)",
    harness_name=ctx("harnessName") or "workspaces_agent_access",
    image_builder_name=ctx("imageBuilderName") or "agent-access-quickstart-ib",
    local_user=ctx("localUser") or "ADMINISTRATOR",
    model_id=ctx("modelId") or "global.anthropic.claude-sonnet-5-5",
    screenshot_bucket=ctx("screenshotBucket") or None,
    skills=list_ctx("skills"),
    switch_users=list_ctx("switchUsers"),
    image_name=ctx("imageName") or "AppStream-WinServer2025-08-31-2026",
    instance_type=ctx("instanceType") or "stream.standard.medium",
    subnet_id=ctx("subnetId") or None,
    security_group_id=ctx("securityGroupId") or None,
    availability_zone=ctx("availabilityZone") or None,
    default_internet_access=bool_ctx("defaultInternetAccess", True),
    image_builder_state_tools=bool_ctx("imageBuilderStateTools", True),
    state_tools_wait_seconds=int_ctx("stateToolsWaitSeconds", 240),
    streaming_url_validity_seconds=int_ctx("streamingUrlValiditySeconds", 60),
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=region,
    ),
)

app.synth()
