#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build the Agent Access MCP server URL for an OAuth client on a non-domain-joined fleet.

MCP clients that support remote servers with OAuth (for example Kiro, Claude
Code, Claude Desktop, Cursor, Codex and Gemini) connect to the Agent Access
endpoint directly, without mcp-proxy-for-aws. The URL this builds carries:

- The session to open: workspacesApplicationsStack (the stack name or ARN) and,
  optionally, workspacesApplicationsUserId. Without the user id, the server uses
  the caller's AWS SourceIdentity if present, otherwise the IAM principal.
- Optionally, where to sign in: login_hint, set to your IdP's AWS sign-in URL, so
  AWS Sign-In sends SAML-IdP users straight to their IdP. Leave --idp-url off to
  use the client's default sign-in.

It percent-encodes each value and validates them the way the service does: the
IdP URL must match the login_hint pattern the edge enforces and must not be an
IAM Identity Center portal, and the stack and user id must be non-empty printable
ASCII (the edge drops values that are not). No AWS calls and no imports from
lib/: this only builds a URL. This is the non-domain-joined fleet path. For
domain-joined fleets, use the SAML flow in the README's Domain Join section.

Usage:
    python3 oauth_login_hint.py --stack my-stack
    python3 oauth_login_hint.py --stack my-stack --idp-url "https://myorg.okta.com/home/amazon_aws/0oaxxxx/272"
    python3 oauth_login_hint.py --stack my-stack --idp-url "<url>" --region us-west-2 --user-id agent-01
"""

import argparse
import re
import sys
from urllib.parse import quote, urlencode, urlsplit

MAX_IDP_URL_LENGTH = 1024
# AWS Region ids such as us-east-1, ap-southeast-2 and us-gov-east-1.
REGION_PATTERN = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d+")
# Keep in sync with LOGIN_HINT_PATTERN in PonteMCPCloudFrontEdgeLambda src/handler.ts.
# The edge drops a login_hint that does not fullmatch this, so reject the same here.
LOGIN_HINT_PATTERN = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[\x21\x24-\x7e]*)?")
# IAM Identity Center access portal hosts, which are not supported for login_hint.
PORTAL_HOST = re.compile(r"[a-z0-9-]+\.portal\.[a-z0-9-]+\.app\.aws")
NON_PRINTABLE_ASCII = re.compile(r"[^\x20-\x7e]")


def server_url(region, stack, idp_url=None, user_id=None):
    """The Agent Access MCP server URL: the stack (and optional user) to stream, plus an optional login_hint."""
    params = {}
    if idp_url:
        params["login_hint"] = idp_url
    params["workspacesApplicationsStack"] = stack
    if user_id:
        params["workspacesApplicationsUserId"] = user_id
    query = urlencode(params, quote_via=quote, safe="")
    return f"https://agentaccess-mcp.{region}.api.aws/mcp?{query}"


def validate_region(region):
    """Raise ValueError when region is not a well-formed AWS Region id."""
    if not REGION_PATTERN.fullmatch(region):
        raise ValueError(f"'{region}' is not a valid Region (for example us-east-1)")


def validate_idp_url(idp_url):
    """Raise ValueError when idp_url breaks a rule the service enforces for login_hint."""
    if len(idp_url) > MAX_IDP_URL_LENGTH:
        raise ValueError(f"the IdP sign-in URL is {len(idp_url)} characters; the limit is {MAX_IDP_URL_LENGTH}")
    if not LOGIN_HINT_PATTERN.fullmatch(idp_url):
        raise ValueError(
            "the IdP sign-in URL must be an https URL with a plain ASCII host, no userinfo, "
            "a '/' before any query, and no spaces, quotes or '#' fragment")
    host = (urlsplit(idp_url).hostname or "").rstrip(".")
    if (host in ("awsapps.com", "awsapps.cn")
            or host.endswith((".awsapps.com", ".awsapps.cn"))
            or PORTAL_HOST.fullmatch(host)):
        raise ValueError(
            "IAM Identity Center portal URLs are not supported; use your IdP's "
            "IdP-initiated AWS sign-in link, or sign in with the client's default flow without login_hint")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", required=True, help="the WorkSpaces Applications stack name or ARN to stream")
    parser.add_argument("--idp-url", help="your IdP's IdP-initiated AWS sign-in URL (https); omit for the client's default sign-in")
    parser.add_argument("--region", default="us-east-1", help="the fleet's Region (default: us-east-1)")
    parser.add_argument("--user-id", help="the user id to start the session as (optional)")
    args = parser.parse_args(argv)

    for name, value in (("--stack", args.stack), ("--user-id", args.user_id)):
        if value is not None and (not value.strip() or NON_PRINTABLE_ASCII.search(value)):
            parser.error(f"{name} must be non-empty printable ASCII")
    try:
        validate_region(args.region)
        if args.idp_url:
            validate_idp_url(args.idp_url)
    except ValueError as e:
        parser.error(str(e))

    # The URL goes to stdout so you can pipe it; the instruction goes to stderr.
    print(server_url(args.region, args.stack, args.idp_url, args.user_id))
    print("\nAdd this URL as a remote (HTTP) MCP server in a client that supports OAuth sign-in, "
          "such as Kiro, Claude Code or Claude Desktop.", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1:])
