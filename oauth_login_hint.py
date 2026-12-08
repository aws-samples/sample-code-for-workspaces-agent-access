#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build the Agent Access MCP server URL for an OAuth client on a non-domain-joined fleet.

MCP clients that support remote servers with OAuth (for example Kiro, Claude
Code, Claude Desktop, Cursor, Codex and Gemini) connect to the Agent Access
endpoint directly, without mcp-proxy-for-aws. The URL this builds carries two
things:

- The session to open: workspacesApplicationsStack (the stack name or ARN) and,
  optionally, workspacesApplicationsUserId. Without the user id, the server uses
  the caller's AWS SourceIdentity if present, otherwise the IAM principal.
- Where to sign in: login_hint, set to your IdP's AWS sign-in URL, so AWS Sign-In
  sends you straight to your SAML IdP instead of asking you to pick a method.

It percent-encodes each value, checks the IdP URL is an https URL whose host is
not an IAM Identity Center portal, and prints the URL. Add it as a remote (HTTP)
MCP server in your client. No AWS calls and no imports from lib/: this only
builds a URL. This is the non-domain-joined fleet path. For domain-joined fleets,
use the SAML flow in the README's Domain Join section.

Use your IdP's IdP-initiated AWS sign-in link (your Okta or Entra AWS app link).
IAM Identity Center portal URLs are not supported; sign in with the client's
default flow (no login_hint) instead.

Usage:
    python3 oauth_login_hint.py --idp-url "https://myorg.okta.com/home/amazon_aws/0oaxxxx/272" --stack my-stack
    python3 oauth_login_hint.py --idp-url "<url>" --region us-west-2 --stack my-stack --user-id agent-01
"""

import argparse
import re
import sys
from urllib.parse import quote, urlencode, urlsplit

MAX_IDP_URL_LENGTH = 1024
# AWS Region ids such as us-east-1, ap-southeast-2 and us-gov-east-1.
REGION_PATTERN = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d+")
# IAM Identity Center access portal hosts, which are not supported for login_hint.
PORTAL_HOST = re.compile(r"[a-z0-9-]+\.portal\.[a-z0-9-]+\.app\.aws")


def server_url(region, idp_url, stack, user_id=None):
    """The Agent Access MCP server URL: login_hint plus the stack (and optional user) to stream."""
    params = {"login_hint": idp_url, "workspacesApplicationsStack": stack}
    if user_id:
        params["workspacesApplicationsUserId"] = user_id
    query = urlencode(params, quote_via=quote, safe="")
    return f"https://agentaccess-mcp.{region}.api.aws/mcp?{query}"


def validate_region(region):
    """Raise ValueError when region is not a well-formed AWS Region id."""
    if not REGION_PATTERN.fullmatch(region):
        raise ValueError(f"'{region}' is not a valid Region (for example us-east-1)")


def validate_idp_url(idp_url):
    """Raise ValueError when idp_url breaks a rule the service states for login_hint."""
    if len(idp_url) > MAX_IDP_URL_LENGTH:
        raise ValueError(f"the IdP sign-in URL is {len(idp_url)} characters; the limit is {MAX_IDP_URL_LENGTH}")
    parts = urlsplit(idp_url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("the IdP sign-in URL must be an https:// URL with a host")
    host = parts.hostname.rstrip(".")
    if host == "awsapps.com" or host.endswith(".awsapps.com") or PORTAL_HOST.fullmatch(host):
        raise ValueError(
            "IAM Identity Center portal URLs are not supported; use your IdP's "
            "IdP-initiated AWS sign-in link, or sign in with the client's default flow without login_hint")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--idp-url", required=True, help="your IdP's IdP-initiated AWS sign-in URL (https)")
    parser.add_argument("--stack", required=True, help="the WorkSpaces Applications stack name or ARN to stream")
    parser.add_argument("--region", default="us-east-1", help="the fleet's Region (default: us-east-1)")
    parser.add_argument("--user-id", help="the user id to start the session as (optional)")
    args = parser.parse_args(argv)

    try:
        validate_region(args.region)
        validate_idp_url(args.idp_url)
    except ValueError as e:
        parser.error(str(e))

    # The URL goes to stdout so you can pipe it; the instruction goes to stderr.
    print(server_url(args.region, args.idp_url, args.stack, args.user_id))
    print("\nAdd this URL as a remote (HTTP) MCP server in a client that supports OAuth sign-in, "
          "such as Kiro, Claude Code or Claude Desktop.", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1:])
