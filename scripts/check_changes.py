#!/usr/bin/env python3
"""Check GitHub activity cheaply before fetching and rendering profile data."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
API_TIMEOUT_SECONDS = 10
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}\Z")

GRAPHQL_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!, $prQuery: String!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalContributions
    }
  }
  search(
    query: $prQuery
    type: ISSUE
    first: 1
  ) {
    issueCount
    nodes {
      ... on PullRequest {
        updatedAt
      }
    }
  }
}
"""


class ChangeCheckError(RuntimeError):
    """Raised when GitHub activity cannot be read safely."""


def _request_json(url: str, token: str, body: dict[str, Any] | None = None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "profile-readme-change-check",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            return json.loads(response.read())
    except (URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise ChangeCheckError("GitHub activity request failed") from None


def _required_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ChangeCheckError("GitHub returned an unexpected activity response")
    return value


def _year_window(now: datetime) -> tuple[str, str]:
    utc_now = now.astimezone(timezone.utc)
    year_start = utc_now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return (
        year_start.isoformat().replace("+00:00", "Z"),
        utc_now.isoformat().replace("+00:00", "Z"),
    )


def create_fingerprint(
    contributions: int,
    pull_requests: int,
    latest_pr_update: str,
    latest_event_id: str,
) -> str:
    """Return a SHA-256 fingerprint for the four public activity indicators."""
    activity = (
        f"contrib:{contributions}|prs:{pull_requests}|"
        f"pr_updated:{latest_pr_update}|event:{latest_event_id}"
    )
    return hashlib.sha256(activity.encode("utf-8")).hexdigest()


def fingerprint_changed(new_fingerprint: str, stored_fingerprint: str | None) -> bool:
    """Treat missing or malformed stored values as requiring a rebuild."""
    if stored_fingerprint is None:
        return True
    stored = stored_fingerprint.strip()
    return not FINGERPRINT_RE.fullmatch(stored) or new_fingerprint != stored


def fetch_activity_fingerprint(
    token: str,
    username: str,
    now: datetime | None = None,
) -> tuple[str, int, int]:
    """Fetch activity using one GraphQL request and one authenticated REST request."""
    current_time = now or datetime.now(timezone.utc)
    from_time, to_time = _year_window(current_time)
    graphql_response = _required_mapping(
        _request_json(
            GRAPHQL_ENDPOINT,
            token,
            {
                "query": GRAPHQL_QUERY,
                "variables": {
                    "login": username,
                    "from": from_time,
                    "to": to_time,
                    "prQuery": f"author:{username} type:pr sort:updated-desc",
                },
            },
        )
    )
    if graphql_response.get("errors"):
        raise ChangeCheckError("GitHub GraphQL activity request failed")

    data = _required_mapping(graphql_response.get("data"))
    user = _required_mapping(data.get("user"))
    contributions_collection = _required_mapping(user.get("contributionsCollection"))
    search = _required_mapping(data.get("search"))
    try:
        contributions = int(contributions_collection["totalContributions"])
        pull_requests = int(search["issueCount"])
    except (KeyError, TypeError, ValueError):
        raise ChangeCheckError("GitHub returned incomplete activity counts") from None

    nodes = search.get("nodes")
    if not isinstance(nodes, list):
        raise ChangeCheckError("GitHub returned an unexpected pull request response")
    if pull_requests == 0:
        latest_pr_update = "none"
    else:
        if not nodes or not isinstance(nodes[0], dict):
            raise ChangeCheckError("GitHub returned an incomplete pull request response")
        latest_pr_update = nodes[0].get("updatedAt")
        if not isinstance(latest_pr_update, str) or not latest_pr_update:
            raise ChangeCheckError("GitHub returned an incomplete pull request timestamp")

    events = _request_json(
        f"https://api.github.com/users/{quote(username, safe='')}/events?per_page=1",
        token,
    )
    if not isinstance(events, list):
        raise ChangeCheckError("GitHub returned an unexpected events response")
    if not events:
        latest_event_id = "none"
    else:
        event = _required_mapping(events[0])
        event_id = event.get("id")
        if isinstance(event_id, (str, int)) and str(event_id).isdigit():
            latest_event_id = str(event_id)
        else:
            raise ChangeCheckError("GitHub returned an incomplete event response")

    fingerprint = create_fingerprint(
        contributions,
        pull_requests,
        latest_pr_update,
        latest_event_id,
    )
    return fingerprint, contributions, pull_requests


def _write_outputs(changed: bool, fingerprint: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"changed={'true' if changed else 'false'}", f"fingerprint={fingerprint}"]
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stored-fingerprint-file",
        type=Path,
        help="File containing the fingerprint fetched from the generated branch",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Skip the comparison and always request a rebuild",
    )
    args = parser.parse_args(argv)

    token = os.environ.get("GH_STATS_TOKEN") or os.environ.get("GITHUB_TOKEN")
    username = os.environ.get("GH_USERNAME", "").strip()
    if not token or not username:
        print("Change check requires GH_STATS_TOKEN (or GITHUB_TOKEN) and GH_USERNAME.", file=sys.stderr)
        return 1

    try:
        fingerprint, contributions, pull_requests = fetch_activity_fingerprint(token, username)
        stored_fingerprint = None
        if args.stored_fingerprint_file and args.stored_fingerprint_file.is_file():
            stored_fingerprint = args.stored_fingerprint_file.read_text(encoding="utf-8")
        changed = args.force or fingerprint_changed(fingerprint, stored_fingerprint)
        _write_outputs(changed, fingerprint)
    except (ChangeCheckError, OSError):
        print("::warning::Activity check failed; forcing a full rebuild.", file=sys.stderr)
        return 1

    print(
        f"Activity counts: contributions={contributions}, pull_requests={pull_requests}; "
        f"fingerprint={fingerprint}"
    )
    if not changed:
        print("No changes detected, skipping rebuild")
    else:
        print("Changes detected; rebuilding")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
