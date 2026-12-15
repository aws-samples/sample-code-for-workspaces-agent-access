# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Image builder tools (status, reboot, streaming_url), served through an AgentCore Gateway Lambda target.

The tools act on one image builder, IMAGE_BUILDER_NAME, fixed at deploy time. The agent can't name
another one, and the function's IAM policy allows only that one.

There are no start or stop tools on purpose. While the builder is stopped, the harness can't load its
desktop tool, so every invocation fails before the agent runs: an agent that stopped its builder could
never start it again. The user stops and starts the builder.

Image builders have no reboot API, so reboot stops the builder and starts it again. It stops only a
RUNNING builder. In any other state it only starts it, so calling reboot again to finish a reboot that
stopped the builder but ran out of time doesn't restart it a second time. reboot and status wait up to
WAIT_SECONDS. A call that runs out of time returns done=false, and the result says which tool to call
to keep waiting.

streaming_url (on when STREAMING_URL_VALIDITY_SECONDS is set) creates a URL that opens the desktop in a
browser. With agent access on, whoever opens it can only watch, and can stop the agent. The URL is a
credential, and it goes back to the model, so it is kept short-lived. Without agent access the URL would sign
its holder in as an administrator, so streaming_url refuses when the builder has no agent access.
"""

import os
import time
from datetime import timezone

import boto3
import botocore
from botocore.exceptions import ClientError

IMAGE_BUILDER_NAME = os.environ["IMAGE_BUILDER_NAME"]
WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "240"))
# How long a new streaming URL stays valid. Unset (0) leaves the streaming_url tool out.
STREAMING_URL_VALIDITY = int(os.environ.get("STREAMING_URL_VALIDITY_SECONDS", "0"))
POLL_SECONDS = 10
# The gateway names tools <target>___<tool>.
TOOL_DELIMITER = "___"
# reboot can't recover a builder from these.
TERMINAL_STATES = ("FAILED", "DELETING")
# Another change is already under way; keep waiting rather than report an error.
RETRYABLE_ERRORS = ("ConcurrentModificationException",)
# The builder isn't changing state in these, so status doesn't wait.
SETTLED_STATES = ("RUNNING", "STOPPED") + TERMINAL_STATES

appstream = boto3.client("appstream")

# goal state -> (state the action applies to, API name, action)
ACTIONS = {
    "RUNNING": ("STOPPED", "StartImageBuilder", appstream.start_image_builder),
    "STOPPED": ("RUNNING", "StopImageBuilder", appstream.stop_image_builder),
}
RUNNING_MESSAGE = (
    "The image builder is running. If you have the desktop tools, take a screenshot to connect; the first "
    "connection after a restart can take up to 2 minutes. If that screenshot fails because the session has ended "
    "(for example AGENTIC_SESSION_STOPPED_BY_HUMAN), don't retry it in this reply: the desktop tools reconnect "
    "when the user sends their next message, so tell the user the builder is ready and ask them to send one (for "
    "example, \"continue\"). If you don't have the desktop tools (they are turned off for this conversation), "
    "tell the user the builder is ready and that the desktop tools need to be turned back on."
)
STOPPED_MESSAGE = (
    "The image builder is stopped and not billed. You can't use the desktop until it is running. Tell the user: "
    "they start it (the WorkSpaces Applications console, or aws appstream start-image-builder). If they ask you "
    "to start it, call reboot, which only starts a builder that isn't running."
)
NOT_RECOVERABLE = "Reboot can't change that."


class Unfinished(Exception):
    """The builder didn't reach the goal: it's in a terminal state, an action failed, or time ran out."""

    def __init__(self, builder: dict, message: str | None = None, acted: bool = False) -> None:
        super().__init__(message)
        self.builder = builder
        self.message = message  # None means time ran out
        self.acted = acted  # whether the service accepted the stop or start


def describe() -> dict:
    return appstream.describe_image_builders(Names=[IMAGE_BUILDER_NAME])["ImageBuilders"][0]


def report(builder: dict, message: str, done: bool | None = None) -> dict:
    out = {"image_builder": IMAGE_BUILDER_NAME, "state": builder["State"], "message": message}
    if done is not None:
        out["done"] = done
    reason = builder.get("StateChangeReason")
    if reason:
        out["state_change_reason"] = {"code": reason.get("Code"), "message": reason.get("Message")}
    errors = builder.get("ImageBuilderErrors")
    if errors:
        out["errors"] = [{"code": e.get("ErrorCode"), "message": e.get("ErrorMessage")} for e in errors]
    return out


def status() -> dict:
    """Report the state, waiting up to WAIT_SECONDS while the builder is changing state. Changes nothing."""
    deadline = time.monotonic() + WAIT_SECONDS
    builder = describe()
    while builder["State"] not in SETTLED_STATES:
        if time.monotonic() + POLL_SECONDS > deadline:
            return report(builder, f"The image builder is {builder['State']} (changing state) after waiting "
                                   f"{WAIT_SECONDS} s. Call status to keep waiting.", done=False)
        time.sleep(POLL_SECONDS)
        builder = describe()
    state = builder["State"]
    if state in TERMINAL_STATES:
        return report(builder, f"The image builder is {state}. {NOT_RECOVERABLE}", done=True)
    return report(builder, RUNNING_MESSAGE if state == "RUNNING" else STOPPED_MESSAGE, done=True)


def reach(goal: str, deadline: float) -> dict:
    """Wait for the goal state, acting once when the builder is in the state the action applies to.

    In any other state (PENDING, STOPPING, REBOOTING, SNAPSHOTTING, ...) wait for it to settle first.
    Act at most once, so a describe that lags the action doesn't repeat it.
    """
    from_state, api, action = ACTIONS[goal]
    acted = False
    while True:
        builder = describe()
        state = builder["State"]
        if state == goal:
            return builder
        if state in TERMINAL_STATES:
            raise Unfinished(builder, f"The image builder is {state}. {NOT_RECOVERABLE}")
        if state == from_state and not acted:
            try:
                action(Name=IMAGE_BUILDER_NAME)
                acted = True
            except ClientError as e:
                if e.response["Error"]["Code"] not in RETRYABLE_ERRORS:
                    raise Unfinished(builder, f"{api} failed: {e.response['Error']['Message']}") from None
        if time.monotonic() + POLL_SECONDS > deadline:
            raise Unfinished(describe(), acted=acted)
        time.sleep(POLL_SECONDS)


def reboot() -> dict:
    """Stop a RUNNING builder and start it again; start any other one. One WAIT_SECONDS budget for both."""
    deadline = time.monotonic() + WAIT_SECONDS
    # Not running, so a start is the fresh boot a reboot would give. This also lets a repeated reboot
    # call finish a reboot that stopped the builder but ran out of time, instead of restarting it again.
    goals = ("STOPPED", "RUNNING") if describe()["State"] == "RUNNING" else ("RUNNING",)
    try:
        for goal in goals:
            builder = reach(goal, deadline)
    except Unfinished as u:
        if u.message:
            # A terminal state or a failed action: waiting won't change it.
            return report(u.builder, u.message, done=True)
        state = u.builder["State"]
        if state in ("STOPPED", "STOPPING"):
            # The start hasn't begun, so another reboot call only starts the builder.
            next_step = "Call reboot to finish: on a builder that isn't running, it only starts it."
        elif goal == "STOPPED" and not u.acted:
            # The stop was never accepted, so nothing has restarted yet.
            if state == "RUNNING":
                next_step = "It didn't stop, so it hasn't restarted. Call reboot again to restart it."
            else:
                # Busy with another change (UPDATING, PENDING, SNAPSHOTTING, ...). A reboot call now would only
                # wait for it to be RUNNING, because reboot stops only a RUNNING builder.
                next_step = ("It is busy with another change and hasn't stopped, so it hasn't restarted. Call status "
                             "until it settles, then call reboot again to restart it.")
        else:
            # The start is under way. A reboot call that finds the builder RUNNING would restart it again,
            # so wait with status, which changes nothing.
            next_step = "Call status to wait until it is RUNNING. Don't call reboot again: it would restart it."
        return report(u.builder, f"The image builder is {state} after waiting {WAIT_SECONDS} s. {next_step}",
                      done=False)
    restarted = "The image builder restarted. " if len(goals) > 1 else "The image builder started. "
    return report(builder, restarted + RUNNING_MESSAGE, done=True)


def sdk_reports_agent_access() -> bool:
    """Whether this SDK's AppStream model has ImageBuilder.AgentAccessConfig (botocore 1.44.3 and later).

    botocore drops response fields its model doesn't define, so with an older SDK DescribeImageBuilders never
    shows agent access. The function is bundled with a newer SDK (requirements.txt), so this is a safeguard.
    """
    return "AgentAccessConfig" in appstream.meta.service_model.shape_for("ImageBuilder").members


def agent_access_enabled(builder: dict) -> bool:
    """Whether the builder has agent access on. DescribeImageBuilders returns AgentAccessConfig only then."""
    settings = (builder.get("AgentAccessConfig") or {}).get("Settings") or []
    return any(setting.get("Permission") == "ENABLED" for setting in settings)


def streaming_url() -> dict:
    """Create a URL that opens the desktop in a browser. Agent access makes the session watch-only."""
    builder = describe()
    state = builder["State"]
    if state != "RUNNING":
        next_step = NOT_RECOVERABLE if state in TERMINAL_STATES else \
            "Tell the user; once it is running, call streaming_url again."
        return report(builder, f"The image builder is {state}, and a streaming URL needs it RUNNING. {next_step}")
    if not sdk_reports_agent_access():
        print(f"ERROR: botocore {botocore.__version__} doesn't model ImageBuilder.AgentAccessConfig; "
              "bundle a newer SDK (image_builder_tools/requirements.txt)")
        return report(builder, (
            "This function's AWS SDK is too old to report whether agent access is on, so no URL was created. Tell "
            "the user: the stack must be deployed with the SDK in image_builder_tools/requirements.txt."
        ))
    # Fail closed: without agent access the URL isn't watch-only. Turning agent access off needs the builder
    # stopped and started again, so it can't change between this check and creating the URL.
    if not agent_access_enabled(builder):
        return report(builder, (
            "Agent access isn't turned on for this image builder, so a streaming URL would sign the viewer in as "
            "an administrator instead of letting them watch. No URL was created. Tell the user."
        ))
    response = appstream.create_image_builder_streaming_url(Name=IMAGE_BUILDER_NAME, Validity=STREAMING_URL_VALIDITY)
    expires_at = response["Expires"].astimezone(timezone.utc).isoformat(timespec="seconds")
    out = report(builder, (
        f"Give streaming_url to the user exactly as written, with the time it expires ({expires_at}), and nowhere "
        "else: it is a credential. It opens this desktop in a browser, where the viewer can only watch. The viewer "
        "can choose Stop, which ends your desktop access until the image builder restarts. After it expires it "
        "can't be opened; call streaming_url again for a new one."
    ))
    out["streaming_url"] = response["StreamingURL"]
    out["expires_at"] = expires_at
    return out


def handler(event, context):
    full_name = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full_name.split(TOOL_DELIMITER, 1)[-1]
    try:
        if tool == "status":
            return status()
        if tool == "reboot":
            return reboot()
        if tool == "streaming_url" and STREAMING_URL_VALIDITY:
            return streaming_url()
    except ClientError as e:
        return {"image_builder": IMAGE_BUILDER_NAME, "error": e.response["Error"]["Message"]}
    return {"error": f"unknown tool {full_name}"}
