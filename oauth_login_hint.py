#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build the Agent Access MCP server URL for an OAuth client, with a login_hint.

MCP clients that support remote servers with OAuth (for example Claude Desktop
and Kiro) connect to the Agent Access endpoint directly, without
mcp-proxy-for-aws. If your AWS access comes from a SAML IdP, adding your IdP's
AWS sign-in URL to the server URL as login_hint sends you straight to your IdP
when the client signs in.

This prints the server URL with the IdP URL percent-encoded into login_hint. Add
that URL as a remote (HTTP) MCP server in your client. It checks the rules the
service documents so the login_hint works: the IdP URL must be an https URL with
a host and at most 1,024 characters, and it is percent-encoded so its own query
string is not read as part of the server URL. No AWS calls and no imports from
lib/: this only builds a URL.

Use your IdP's IdP-initiated AWS sign-in link (your Okta or Entra AWS app link).
IAM Identity Center portal URLs (awsapps.com) are not supported; sign in with the
client's default flow (no login_hint) instead.

Usage:
    python3 oauth_login_hint.py --idp-url "https://myorg.okta.com/home/amazon_aws/0oaxxxx/272"
    python3 oauth_login_hint.py --idp-url "<url>" --region us-west-2
"""

import argparse
import re
import sys
from urllib.parse import quote, urlsplit

MAX_IDP_URL_LENGTH = 1024
# AWS Region ids such as us-east-1, ap-southeast-2 and us-gov-east-1.
REGION_PATTERN = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d+")


def server_url(region, idp_url):
    """The Agent Access MCP server URL for region, with idp_url percent-encoded into login_hint."""
    base = f"https://agentaccess-mcp.{region}.api.aws/mcp"
    return f"{base}?login_hint={quote(idp_url, safe='')}"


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
    if parts.hostname.endswith(".awsapps.com"):
        raise ValueError(
            "IAM Identity Center portal URLs (awsapps.com) are not supported; use your IdP's "
            "IdP-initiated AWS sign-in link, or sign in with the client's default flow without login_hint")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--idp-url", required=True, help="your IdP's IdP-initiated AWS sign-in URL (https, <= 1024 chars)")
    parser.add_argument("--region", default="us-east-1", help="the fleet's Region (default: us-east-1)")
    args = parser.parse_args(argv)

    try:
        validate_region(args.region)
        validate_idp_url(args.idp_url)
    except ValueError as e:
        parser.error(str(e))

    # The URL goes to stdout so you can pipe it; the instruction goes to stderr.
    print(server_url(args.region, args.idp_url))
    print("\nAdd this URL as a remote (HTTP) MCP server in a client that supports OAuth sign-in, "
          "such as Claude Desktop or Kiro.", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1:])
