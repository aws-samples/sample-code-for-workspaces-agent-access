#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Use the application catalog tools: launch_application and toggle_app_switcher.

Connects, reads the launch_application tool from tools/list and prints its
description, which lists the application ids the fleet image's catalog offers.
Given one or more ids, it launches each app with launch_application and saves a
screenshot. Then, on an AppView fleet where toggle_app_switcher is listed, it
opens the app-switcher overlay, screenshots it, and closes it again. No model is
involved: these are the calls an agent makes to open catalog apps and switch
between them. Self-contained like quickstart.py, with no imports from lib/.

launch_application is faster and more reliable than finding an app in the Start
menu, when the app is in the catalog. The valid ids depend on the image, so read
them from the description this prints rather than hard-coding them.

toggle_app_switcher only opens or closes the overlay, and it is listed only on
AppView fleets (Stream view is Application). Bringing a specific app to the
foreground needs a left_click on its thumbnail at coordinates read from a
screenshot, which this no-model script does not do, so it stops at opening the
overlay and screenshotting it.

Prerequisites:
    pip install "mcp>=2" boto3

Usage:
    # Generate a streaming URL (valid 1 hour):
    STREAMING_URL=$(scripts/streaming_url.sh)

    # Print the catalog (the launch_application description):
    python3 app_catalog.py "$STREAMING_URL"

    # Launch one or more apps by their catalog ids, then show the app switcher:
    python3 app_catalog.py "$STREAMING_URL" chrome Code
"""

import asyncio
import base64
import json
import os
import sys
import tempfile

import boto3
import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

# ─── Configuration ────────────────────────────────────────────────────────────

REGION = "us-east-1"
MCP_ENDPOINT = f"https://agentaccess-mcp.{REGION}.api.aws/mcp"
MCP_SERVICE = "agentaccess-mcp"
# Stateless MCP only: this sample passes mcpSessionId itself, so it cannot run on a stateful fallback.
MCP_PROTOCOL = "2026-07-28"
LAUNCH_TOOL = "agentaccess___launch_application"
SWITCHER_TOOL = "agentaccess___toggle_app_switcher"
LAUNCH_SCREENSHOT_PATH = os.path.join(tempfile.gettempdir(), "app_catalog_launched.png")
SWITCHER_SCREENSHOT_PATH = os.path.join(tempfile.gettempdir(), "app_catalog_switcher.png")
# The desktop takes a moment to show a launched app or the overlay before the screenshot.
SETTLE_SECONDS = 4

if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
    print("Usage: python3 app_catalog.py <STREAMING_URL> [APPLICATION_ID ...]")
    print("       STREAMING_URL=$(scripts/streaming_url.sh)")
    print("Omit APPLICATION_ID to print the catalog without launching anything.")
    sys.exit(1)

streaming_url = sys.argv[1]
application_ids = sys.argv[2:]

# ─── 1. Sign requests for the Agent Access MCP Server ────────────────────────

class SigV4(httpx2.Auth):
    requires_request_body = True

    def __init__(self):
        self.credentials = boto3.Session().get_credentials()
        if self.credentials is None:
            raise RuntimeError("No AWS credentials found for MCP signing (check aws sts get-caller-identity).")

    def auth_flow(self, request):
        headers = {k: v for k, v in request.headers.items() if k.lower() != "connection"}
        aws_request = AWSRequest(method=request.method, url=str(request.url), data=request.content, headers=headers)
        SigV4Auth(self.credentials.get_frozen_credentials(), MCP_SERVICE, REGION).add_auth(aws_request)
        request.headers.update(dict(aws_request.headers))
        yield request

# ─── 2. Connect, read the catalog, launch apps, show the switcher, then close ─

async def main(streaming_url, application_ids):
    async with httpx2.AsyncClient(
        auth=SigV4(),
        headers={"X-Amzn-AgentAccess-Streaming-Session-Url": streaming_url},
        timeout=httpx2.Timeout(30.0, read=300.0),
    ) as http_client:
        async with Client(streamable_http_client(MCP_ENDPOINT, http_client=http_client), mode=MCP_PROTOCOL) as mcp:
            session_id = await open_session(mcp)
            try:
                tools = {t.name: t for t in await list_all_tools(mcp)}
                launch = tools.get(LAUNCH_TOOL)
                if launch is None:
                    raise RuntimeError(
                        f"{LAUNCH_TOOL} is not listed. The image has no application catalog, "
                        "or the fleet is still connecting (retry).")
                print_catalog(launch)
                has_switcher = SWITCHER_TOOL in tools
                print(f"\n{SWITCHER_TOOL} is {'listed (AppView fleet)' if has_switcher else 'not listed (Desktop fleet)'}.")

                if not application_ids:
                    print("\nNo APPLICATION_ID given, so nothing was launched. "
                          "Pass one or more ids above to launch them and show the app switcher.")
                    return

                for application_id in application_ids:
                    await launch_app(mcp, session_id, application_id)
                await settle(mcp, session_id)
                save_screenshot(
                    await mcp.call_tool("agentaccess___screenshot", {"mcpSessionId": session_id}),
                    LAUNCH_SCREENSHOT_PATH, "after launching")

                if has_switcher:
                    await show_app_switcher(mcp, session_id)
                else:
                    print("\nSkipping the app switcher: this fleet does not list toggle_app_switcher.")
            finally:
                await close_session(mcp, session_id)


async def open_session(mcp):
    """Open the stateless (2026-07-28) session and return its id.

    The screenshot attaches the desktop and returns the session id. The first call passes
    mcpSessionId "NEW"; every later call passes the id it returns.
    """
    opened = await mcp.call_tool("agentaccess___screenshot", {"mcpSessionId": "NEW"})
    session_id = find_session_id(opened)
    if session_id is None:
        raise RuntimeError(f"Could not open a stateless session ({MCP_PROTOCOL}): {opened.content}")
    if opened.is_error:
        # The session exists even though its first screenshot failed: close it before giving up.
        await close_session(mcp, session_id)
        raise RuntimeError(f"The first screenshot failed: {opened.content}")
    return session_id


async def list_all_tools(mcp):
    """Every tool in tools/list. The list can come back in pages, each pointing to the next with next_cursor."""
    tools, cursor = [], None
    while True:
        page = await mcp.list_tools(cursor=cursor)
        tools.extend(page.tools)
        if page.next_cursor is None:
            return tools
        cursor = page.next_cursor


def print_catalog(launch):
    """Print the launch_application description, which lists the image's catalog ids."""
    print("── Application catalog (from the launch_application description in tools/list)")
    print(launch.description or "(no description; the image may list no catalog ids)")


async def launch_app(mcp, session_id, application_id):
    """Launch one catalog app by id, raising when the service refuses it."""
    print(f"\n── Launching {application_id!r}")
    result = await mcp.call_tool(LAUNCH_TOOL, {"mcpSessionId": session_id, "id": application_id})
    print(f"isError: {result.is_error}")
    if result.content and result.content[0].type == "text":
        print(result.content[0].text)
    if result.is_error:
        raise RuntimeError(
            f"The service refused to launch {application_id!r}. "
            "Check it against the ids in the catalog printed above.")


async def show_app_switcher(mcp, session_id):
    """Open the app-switcher overlay, screenshot it, then close it again.

    toggle_app_switcher only toggles the overlay. This opens it and screenshots it so you can see
    the launched apps; it does not click a thumbnail to bring one to the foreground.
    """
    print("\n── Opening the app switcher (toggle_app_switcher)")
    opened = await mcp.call_tool(SWITCHER_TOOL, {"mcpSessionId": session_id})
    if opened.is_error:
        raise RuntimeError(f"toggle_app_switcher failed to open the overlay: {opened.content}")
    await settle(mcp, session_id)
    save_screenshot(
        await mcp.call_tool("agentaccess___screenshot", {"mcpSessionId": session_id}),
        SWITCHER_SCREENSHOT_PATH, "of the app switcher")
    print("\n── Closing the app switcher (toggle_app_switcher)")
    closed = await mcp.call_tool(SWITCHER_TOOL, {"mcpSessionId": session_id})
    if closed.is_error:
        print(f"toggle_app_switcher failed to close the overlay: {closed.content}", file=sys.stderr)


async def settle(mcp, session_id):
    """Wait for a launched app or the overlay to appear, using the service wait tool when it is listed."""
    try:
        await mcp.call_tool("agentaccess___wait", {"mcpSessionId": session_id, "duration": SETTLE_SECONDS})
    except Exception:
        await asyncio.sleep(SETTLE_SECONDS)


async def close_session(mcp, session_id):
    """Close the stateless session (it sends no HTTP DELETE), reporting a failed close."""
    try:
        closed = await mcp.call_tool("agentaccess___close_session", {"mcpSessionId": session_id})
    except Exception as e:
        print(f"\nclose_session errored for {session_id}: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if closed.is_error:
        print(f"\nclose_session failed for {session_id}: {closed.content}", file=sys.stderr)
    else:
        print(f"\nClosed session {session_id}")


def find_session_id(result):
    """The id in the {"mcpSessionId": ...} text block the service adds to every stateless result, or None."""
    for block in reversed(result.content):
        if block.type != "text":
            continue
        try:
            value = json.loads(block.text)
        except ValueError:
            continue
        if isinstance(value, dict) and "mcpSessionId" in value:
            return value["mcpSessionId"]
    return None


def save_screenshot(result, path, label):
    """Write the screenshot in result to path, or report that it held none."""
    for block in result.content:
        if block.type == "image":
            png = base64.b64decode(block.data)
            with open(path, "wb") as f:
                f.write(png)
            print(f"Screenshot {label}: {path} ({len(png)} bytes)")
            return
    print(f"No screenshot {label}.")


asyncio.run(main(streaming_url, application_ids))
