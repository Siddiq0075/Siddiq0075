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
from urllib.error import HTTPError, URLError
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


class ActivityDataError(ChangeCheckError):
    """An unexpected response from one or more activity data sources."""

    def __init__(self, sources: tuple[str, ...], message: str) -> None:
        self.sources = sources
        super().__init__(message)


class ActivityRequestError(ChangeCheckError):
    """A GitHub API failure with safe diagnostic metadata."""

    def __init__(
        self,
        sources: tuple[str, ...],
        exception_class: str,
        status_code: int | None,
        api_message: str,
    ) -> None:
        self.sources = sources
        self.exception_class = exception_class
        self.status_code = status_code
        self.api_message = api_message
        super().__init__(api_message)


def _safe_api_message(payload: Any, token: str) -> str:
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, str) or not message.strip():
        return "No API error message returned"

    safe_message = message.replace(token, "[redacted]")
    safe_message = re.sub(r"https?://\S+", "[redacted URL]", safe_message)
    safe_message = re.sub(
        r"\b[\w.-]+/[\w.-]+\b",
        "[redacted repository]",
        safe_message,
    )
    safe_message = re.sub(r"""(["']).*?\1""", "[redacted]", safe_message)
    safe_message = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", safe_message)
    return " ".join(safe_message.split())[:300]


def _error_payload(error: HTTPError) -> Any:
    try:
        return json.loads(error.read())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _request_json(
    url: str,
    token: str,
    sources: tuple[str, ...],
    body: dict[str, Any] | None = None,
) -> Any:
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
            try:
                return json.loads(response.read())
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise ActivityRequestError(
                    sources,
                    type(error).__name__,
                    response.status,
                    "GitHub returned an invalid JSON response",
                ) from None
    except HTTPError as error:
        raise ActivityRequestError(
            sources,
            type(error).__name__,
            error.code,
            _safe_api_message(_error_payload(error), token),
        ) from None
    except (URLError, TimeoutError, OSError) as error:
        raise ActivityRequestError(
            sources,
            type(error).__name__,
            None,
            "No HTTP API error message returned",
        ) from None


def _required_mapping(value: Any, sources: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActivityDataError(sources, "GitHub returned an unexpected activity response")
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
    try:
        graphql_response = _required_mapping(
            _request_json(
                GRAPHQL_ENDPOINT,
                token,
                ("contributions", "PR search"),
                {
                    "query": GRAPHQL_QUERY,
                    "variables": {
                        "login": username,
                        "from": from_time,
                        "to": to_time,
                        "prQuery": f"author:{username} type:pr sort:updated-desc",
                    },
                },
            ),
            ("contributions", "PR search"),
        )
    except ActivityRequestError as error:
        if error.status_code != 404:
            raise
        graphql_response = {"data": {}}

    data = graphql_response.get("data")
    if not isinstance(data, dict):
        data = {}

    failed_sources: set[str] = set()
    errors = graphql_response.get("errors")
    if isinstance(errors, list):
        for error in errors:
            path = error.get("path") if isinstance(error, dict) else None
            if isinstance(path, list) and path:
                if path[0] == "user":
                    failed_sources.add("contributions")
                elif path[0] == "search":
                    failed_sources.add("PR search")
                else:
                    failed_sources.update(("contributions", "PR search"))
            else:
                failed_sources.update(("contributions", "PR search"))

    user = data.get("user")
    contributions_collection = (
        user.get("contributionsCollection")
        if isinstance(user, dict)
        else None
    )
    search = data.get("search")
    try:
        contributions = (
            0
            if "contributions" in failed_sources or not isinstance(contributions_collection, dict)
            else int(contributions_collection["totalContributions"])
        )
    except (KeyError, TypeError, ValueError):
        raise ActivityDataError(
            ("contributions",),
            "GitHub returned incomplete contributions data",
        ) from None

    if "PR search" in failed_sources or not isinstance(search, dict):
        pull_requests = 0
        latest_pr_update = "none"
    else:
        try:
            pull_requests = int(search["issueCount"])
        except (KeyError, TypeError, ValueError):
            raise ActivityDataError(
                ("PR search",),
                "GitHub returned incomplete PR search data",
            ) from None

    if pull_requests == 0:
        latest_pr_update = "none"
    else:
        nodes = search.get("nodes")
        if not isinstance(nodes, list) or not nodes or not isinstance(nodes[0], dict):
            latest_pr_update = "none"
        else:
            latest_pr_update = nodes[0].get("updatedAt")
            if not isinstance(latest_pr_update, str) or not latest_pr_update:
                latest_pr_update = "none"

    try:
        events = _request_json(
            f"https://api.github.com/users/{quote(username, safe='')}/events?per_page=1",
            token,
            ("events",),
        )
    except ActivityRequestError as error:
        if error.status_code != 404:
            raise
        events = []

    if not isinstance(events, list) or not events:
        latest_event_id = "none"
    else:
        event = events[0]
        if not isinstance(event, dict):
            latest_event_id = "none"
        else:
            event_id = event.get("id")
            if isinstance(event_id, (str, int)) and str(event_id).isdigit():
                latest_event_id = str(event_id)
            else:
                latest_event_id = "none"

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
    except ActivityRequestError as error:
        sources = ", ".join(error.sources)
        status = str(error.status_code) if error.status_code is not None else "unavailable"
        print(
            "::warning::Activity check failed for "
            f"{sources}; exception={error.exception_class}; HTTP status={status}; "
            f"API message={error.api_message}. Forcing a full rebuild.",
            file=sys.stderr,
        )
        return 1
    except (ChangeCheckError, OSError) as error:
        sources = (
            ", ".join(error.sources)
            if isinstance(error, ActivityDataError)
            else "contributions, PR search, or events"
        )
        print(
            f"::warning::Activity check failed for {sources}; "
            f"exception={type(error).__name__}; HTTP status=unavailable; "
            f"API message={str(error)[:300]}. Forcing a full rebuild.",
            file=sys.stderr,
        )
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
