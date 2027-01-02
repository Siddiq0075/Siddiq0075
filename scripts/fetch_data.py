#!/usr/bin/env python3
"""Fetch GitHub profile statistics, contributions, commits, and PRs via GraphQL API v4."""

from __future__ import annotations

import argparse
import difflib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

# Allow running both as `python scripts/fetch_data.py` and `python -m scripts.fetch_data`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.utils import (  # noqa: E402
    clean_text,
    first_line,
    format_utc_now,
    parse_iso_datetime,
    resolve_username,
)

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
REQUEST_TIMEOUT_SEC = 30
MAX_RETRIES = 5
DEFAULT_MAX_REPOS = 30
MAX_COMMITS_PER_REPO = 10
TOP_COMMITS_LIMIT = 12
TOP_PRS_LIMIT = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("fetch_data")


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub GraphQL API fails after retries."""


USER_PROFILE_QUERY = """
query($login: String!) {
  user(login: $login) {
    id
    login
    name
    createdAt
    contributionsCollection {
      totalCommitContributions
      totalPullRequestContributions
      totalIssueContributions
      totalPullRequestReviewContributions
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            contributionCount
            date
            weekday
          }
        }
      }
    }
  }
  rateLimit {
    cost
    remaining
    resetAt
  }
}
"""

CONTRIBUTIONS_WINDOW_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalCommitContributions
      totalPullRequestContributions
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            contributionCount
            date
          }
        }
      }
    }
  }
  rateLimit {
    cost
    remaining
    resetAt
  }
}
"""

REPOS_COMMITS_QUERY = """
query($login: String!, $userId: ID!, $first: Int!, $after: String) {
  user(login: $login) {
    repositories(
      first: $first
      after: $after
      ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]
      orderBy: { field: PUSHED_AT, direction: DESC }
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        nameWithOwner
        isPrivate
        pushedAt
        defaultBranchRef {
          target {
            ... on Commit {
              history(first: 10, author: { id: $userId }) {
                nodes {
                  oid
                  messageHeadline
                  committedDate
                  url
                  author {
                    user {
                      id
                    }
                  }
                }
              }
            }
          }
        }
        {extra_branch_fields}
      }
    }
  }
  rateLimit {
    cost
    remaining
    resetAt
  }
}
"""

COMMIT_HISTORY_SELECTION = """
{
  target {
    ... on Commit {
      history(first: 10, author: { id: $userId }) {
        nodes {
          oid
          messageHeadline
          committedDate
          url
          author {
            user {
              id
            }
          }
        }
      }
    }
  }
}
"""

MERGE_COMMIT_PREFIXES = (
    "merge pull request",
    "merge branch",
    "merge remote-tracking branch",
)

PRS_SEARCH_QUERY = """
query($query: String!, $first: Int!, $after: String) {
  search(query: $query, type: ISSUE, first: $first, after: $after) {
    issueCount
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      ... on PullRequest {
        title
        url
        state
        merged
        createdAt
        mergedAt
        additions
        deletions
        repository {
          nameWithOwner
          isPrivate
        }
      }
    }
  }
  rateLimit {
    cost
    remaining
    resetAt
  }
}
"""


def get_auth_token() -> str:
    """Return GitHub API token from GH_STATS_TOKEN or GITHUB_TOKEN."""
    token = os.environ.get("GH_STATS_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token or not token.strip():
        raise GitHubAPIError(
            "Missing GitHub token. Set GH_STATS_TOKEN (recommended) or GITHUB_TOKEN."
        )
    return token.strip()


def _is_retryable_status(status_code: int, body_text: str, headers: Any) -> bool:
    """Determine if an HTTP error response should be retried."""
    if status_code in (429, 500, 502, 503, 504):
        return True
    if status_code == 403:
        lower = body_text.lower()
        if "retry-after" in {k.lower() for k in headers.keys()}:
            return True
        if "rate limit" in lower or "abuse" in lower:
            return True
    return False


def _is_retryable_graphql_errors(errors: list[dict[str, Any]]) -> bool:
    """Determine if GraphQL-level errors represent a transient or rate-limit failure."""
    for err in errors:
        err_type = str(err.get("type", "")).upper()
        msg = str(err.get("message", "")).lower()
        if err_type in ("RATE_LIMITED", "INTERNAL", "MAX_NODE_LIMIT_EXCEEDED"):
            return True
        if any(
            hint in msg
            for hint in ("rate limit", "something went wrong", "timeout", "502", "503")
        ):
            return True
    return False


def run_graphql(
    session: requests.Session,
    query: str,
    variables: dict[str, Any],
    response_errors: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Execute a GitHub GraphQL query with retries, backoff, and rate-limit checks."""
    backoff = 2.0
    last_error: Optional[Exception] = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.post(
                GRAPHQL_ENDPOINT,
                json={"query": query, "variables": variables},
                timeout=REQUEST_TIMEOUT_SEC,
            )
        except requests.RequestException as exc:
            last_error = exc
            if attempt == MAX_RETRIES:
                break
            logger.warning(
                "Network error on attempt %d/%d (%s); retrying in %.1fs",
                attempt,
                MAX_RETRIES,
                type(exc).__name__,
                backoff,
            )
            time.sleep(backoff)
            backoff *= 2
            continue

        if resp.status_code != 200:
            retryable = _is_retryable_status(resp.status_code, resp.text, resp.headers)
            last_error = GitHubAPIError(
                f"HTTP {resp.status_code} from GitHub GraphQL: {resp.text[:400]}"
            )
            if retryable and attempt < MAX_RETRIES:
                retry_after = resp.headers.get("Retry-After")
                wait_sec = float(retry_after) if retry_after and retry_after.isdigit() else backoff
                logger.warning(
                    "HTTP %d on attempt %d/%d; waiting %.1fs before retry",
                    resp.status_code,
                    attempt,
                    MAX_RETRIES,
                    wait_sec,
                )
                time.sleep(min(wait_sec, 60.0))
                backoff *= 2
                continue
            raise last_error

        try:
            payload = resp.json()
        except ValueError as exc:
            raise GitHubAPIError(f"Invalid JSON from GitHub GraphQL: {exc}") from exc

        errors = payload.get("errors")
        if errors:
            if _is_retryable_graphql_errors(errors) and attempt < MAX_RETRIES:
                logger.warning(
                    "Transient GraphQL error on attempt %d/%d; retrying in %.1fs",
                    attempt,
                    MAX_RETRIES,
                    backoff,
                )
                time.sleep(backoff)
                backoff *= 2
                continue
            if not payload.get("data"):
                raise GitHubAPIError("GraphQL request returned errors without data.")
            logger.warning("Partial GraphQL errors received; affected data may be incomplete.")
            if response_errors is not None:
                response_errors.extend(
                    error for error in errors if isinstance(error, dict)
                )

        data = payload.get("data")
        if not isinstance(data, dict):
            raise GitHubAPIError("Missing 'data' object in GraphQL response.")

        rate_limit = data.get("rateLimit")
        if isinstance(rate_limit, dict):
            remaining = rate_limit.get("remaining")
            reset_at = rate_limit.get("resetAt")
            logger.debug("GraphQL rateLimit remaining=%s resetAt=%s", remaining, reset_at)
            if isinstance(remaining, int) and remaining <= 5:
                logger.warning(
                    "GitHub GraphQL rate limit critically low: remaining=%d resetAt=%s",
                    remaining,
                    reset_at,
                )
            if isinstance(remaining, int) and remaining == 0:
                raise GitHubAPIError(
                    f"GitHub GraphQL rate limit exhausted (resets at {reset_at})."
                )

        return data

    raise GitHubAPIError(f"GraphQL request failed after {MAX_RETRIES} attempts: {last_error}")


def compute_streaks(days_by_date: dict[str, int], today_utc: datetime) -> tuple[int, int]:
    """Compute (current_streak, longest_streak) from a mapping of YYYY-MM-DD -> count."""
    if not days_by_date:
        return 0, 0

    today_str = today_utc.strftime("%Y-%m-%d")
    sorted_dates = sorted(d for d in days_by_date if d <= today_str)
    if not sorted_dates:
        return 0, 0

    longest = 0
    running = 0
    prev_dt: Optional[datetime] = None
    for date_str in sorted_dates:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        count = days_by_date[date_str]
        if count > 0:
            if prev_dt is not None and (dt - prev_dt).days == 1:
                running += 1
            else:
                running = 1
            if running > longest:
                longest = running
        else:
            running = 0
        prev_dt = dt

    # Current streak: if today has 0 so far, anchor at yesterday (standard GitHub streak).
    anchor_dt = today_utc.date()
    if days_by_date.get(anchor_dt.strftime("%Y-%m-%d"), 0) == 0:
        anchor_dt = anchor_dt - timedelta(days=1)

    current = 0
    cursor = anchor_dt
    while True:
        key = cursor.strftime("%Y-%m-%d")
        if days_by_date.get(key, 0) > 0:
            current += 1
            cursor = cursor - timedelta(days=1)
        else:
            break

    return current, longest


def fetch_all_time_contributions(
    session: requests.Session,
    login: str,
    created_at_iso: str,
    now_utc: datetime,
) -> dict[str, Any]:
    """Loop year-by-year from user.createdAt to now to aggregate all-time contributions."""
    created_dt = parse_iso_datetime(created_at_iso)
    if created_dt is None:
        raise GitHubAPIError(f"Could not parse user.createdAt={created_at_iso!r}")

    days_by_date: dict[str, int] = {}
    total_commits_all_time = 0
    total_prs_all_time = 0
    total_restricted_all_time = 0

    window_start = created_dt
    while window_start <= now_utc:
        # Stay strictly within GitHub's 1-year window constraint (364d 23h 59m 59s).
        window_end = min(
            window_start + timedelta(days=364, hours=23, minutes=59, seconds=59),
            now_utc,
        )
        logger.info(
            "Fetching contributions window %s -> %s",
            window_start.strftime("%Y-%m-%d"),
            window_end.strftime("%Y-%m-%d"),
        )
        data = run_graphql(
            session,
            CONTRIBUTIONS_WINDOW_QUERY,
            {
                "login": login,
                "from": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        user_node = data.get("user")
        if not user_node:
            raise GitHubAPIError(f"User {login!r} not found during contributions fetch.")

        coll = user_node["contributionsCollection"]
        total_commits_all_time += int(coll.get("totalCommitContributions") or 0)
        total_prs_all_time += int(coll.get("totalPullRequestContributions") or 0)
        total_restricted_all_time += int(coll.get("restrictedContributionsCount") or 0)

        for week in coll["contributionCalendar"]["weeks"]:
            for day in week["contributionDays"]:
                date_key = day["date"]
                count = int(day["contributionCount"] or 0)
                days_by_date[date_key] = max(days_by_date.get(date_key, 0), count)

        window_start = window_end + timedelta(seconds=1)

    total_contributions_all_time = sum(days_by_date.values())
    current_streak, longest_streak = compute_streaks(days_by_date, now_utc)

    return {
        "total_contributions_all_time": total_contributions_all_time,
        "total_commits_all_time": total_commits_all_time,
        "total_prs_all_time": total_prs_all_time,
        "total_restricted_all_time": total_restricted_all_time,
        "current_streak": current_streak,
        "longest_streak": longest_streak,
    }


def _extra_commit_branches() -> list[str]:
    """Return configured extra branches without exposing their names in logs."""
    configured = os.environ.get("COMMIT_BRANCHES", "development")
    branches = (branch.strip() for branch in configured.split(",") if branch.strip())
    return list(dict.fromkeys(branches))


def _commit_query(extra_branches: list[str]) -> tuple[str, dict[str, str]]:
    """Build one repository query containing the default and all extra branches."""
    branch_aliases = {
        f"commitSource{index}": branch
        for index, branch in enumerate(extra_branches)
    }
    extra_fields = "\n".join(
        f"{alias}: ref(qualifiedName: {json.dumps(f'refs/heads/{branch}')}) "
        f"{COMMIT_HISTORY_SELECTION}"
        for alias, branch in branch_aliases.items()
    )
    return REPOS_COMMITS_QUERY.replace("{extra_branch_fields}", extra_fields), branch_aliases


def _debug_commit_counts(
    source_counts: list[int],
    duplicates_removed: int,
    merge_commits_skipped: int,
    not_authored_dropped: int,
    squash_duplicates_removed: int,
) -> None:
    """Print aggregate-only commit diagnostics without names or commit data."""
    if os.environ.get("DEBUG_COMMITS", "").strip().lower() != "true":
        return

    print(f"default branch commits: {source_counts[0]}")
    for index, count in enumerate(source_counts[1:], start=1):
        print(f"extra branch {index} commits: {count}")
    print(f"duplicates removed: {duplicates_removed}")
    print(f"merge commits skipped: {merge_commits_skipped}")
    print(f"not authored by me dropped: {not_authored_dropped}")
    print(f"squash near-duplicates removed: {squash_duplicates_removed}")


def _normalized_commit_message(message: str) -> str:
    normalized = re.sub(r"\s+\(#\d+\)\s*$", "", message.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", normalized))


def _is_near_duplicate(first: str, second: str) -> bool:
    first_normalized = _normalized_commit_message(first)
    second_normalized = _normalized_commit_message(second)
    if not first_normalized or not second_normalized:
        return False
    return difflib.SequenceMatcher(
        None,
        first_normalized,
        second_normalized,
    ).ratio() >= 0.85


def fetch_recent_commits(
    session: requests.Session,
    login: str,
    user_id: str,
    max_repos: int,
) -> list[dict[str, Any]]:
    """Fetch recent commits authored by the user across top N recently pushed repos."""
    extra_branches = _extra_commit_branches()
    query, branch_aliases = _commit_query(extra_branches)
    source_fields = ["defaultBranchRef", *branch_aliases]
    source_counts = [0] * len(source_fields)
    successful_sources = [0] * len(source_fields)
    fetched_commits: list[dict[str, Any]] = []
    duplicates_removed = 0
    merge_commits_skipped = 0
    not_authored_dropped = 0
    squash_duplicates_removed = 0
    source_failure_seen = False
    after: Optional[str] = None
    repos_fetched = 0

    while repos_fetched < max_repos:
        batch_size = min(100, max_repos - repos_fetched)
        response_errors: list[dict[str, Any]] = []
        data = run_graphql(
            session,
            query,
            {
                "login": login,
                "userId": user_id,
                "first": batch_size,
                "after": after,
            },
            response_errors=response_errors,
        )
        user_node = data.get("user")
        if not user_node:
            raise GitHubAPIError(f"User {login!r} not found during repositories fetch.")

        repos_conn = user_node["repositories"]
        nodes = repos_conn.get("nodes") or []

        failed_sources_by_node: dict[int, set[str]] = {}
        page_failed = False
        alias_to_index = {
            source_field: index
            for index, source_field in enumerate(source_fields)
        }
        for error in response_errors:
            path = error.get("path")
            if not isinstance(path, list):
                source_failure_seen = True
                page_failed = True
                continue
            if "repositories" not in path:
                continue
            source_failure_seen = True
            if "nodes" not in path:
                page_failed = True
                continue
            node_path_index = path.index("nodes") + 1
            if node_path_index >= len(path) or not isinstance(path[node_path_index], int):
                page_failed = True
                continue
            node_index = path[node_path_index]
            source_path_index = node_path_index + 1
            source_field = (
                path[source_path_index]
                if source_path_index < len(path)
                else None
            )
            if source_field in alias_to_index:
                failed_sources_by_node.setdefault(node_index, set()).add(source_field)
            else:
                failed_sources_by_node.setdefault(node_index, set()).update(source_fields)

        if not nodes:
            if source_failure_seen:
                logger.warning("A commit history source failed; continuing.")
            break

        for node_index, repo in enumerate(nodes):
            if not repo:
                continue
            repos_fetched += 1
            repo_name = repo["nameWithOwner"]
            is_private = bool(repo.get("isPrivate"))
            failed_sources = failed_sources_by_node.get(node_index, set())
            for source_index, source_field in enumerate(source_fields):
                if page_failed or source_field in failed_sources:
                    logger.warning(
                        "A commit history source failed for a repository; continuing."
                    )
                    continue
                branch_ref = repo.get(source_field)
                if not isinstance(branch_ref, dict):
                    continue
                successful_sources[source_index] += 1
                target = branch_ref.get("target")
                history = target.get("history") if isinstance(target, dict) else None
                history_nodes = history.get("nodes") if isinstance(history, dict) else None
                if not isinstance(history_nodes, list):
                    continue
                for commit in history_nodes:
                    if not isinstance(commit, dict):
                        continue
                    source_counts[source_index] += 1
                    author = commit.get("author")
                    author_user = author.get("user") if isinstance(author, dict) else None
                    author_id = author_user.get("id") if isinstance(author_user, dict) else None
                    if author_id is not None and author_id != user_id:
                        not_authored_dropped += 1
                        continue
                    oid = commit.get("oid")
                    if not isinstance(oid, str) or not oid:
                        continue
                    fetched_commits.append(
                        {
                            "oid": oid,
                            "source_index": source_index,
                            "repo": repo_name,
                            "is_private": is_private,
                            "message": first_line(commit.get("messageHeadline") or ""),
                            "committed_at": commit.get("committedDate") or "",
                            "url": commit.get("url") or "",
                        }
                    )

        page_info = repos_conn["pageInfo"]
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")

    if source_failure_seen and not any(successful_sources):
        _debug_commit_counts(
            source_counts,
            duplicates_removed,
            merge_commits_skipped,
            not_authored_dropped,
            squash_duplicates_removed,
        )
        raise GitHubAPIError("All commit history sources failed.")

    unique_commits: list[dict[str, Any]] = []
    seen_oids: set[str] = set()
    for commit in fetched_commits:
        if commit["oid"] in seen_oids:
            duplicates_removed += 1
            continue
        seen_oids.add(commit["oid"])
        unique_commits.append(commit)

    include_merges = os.environ.get("INCLUDE_MERGE_COMMITS", "").strip().lower() == "true"
    if not include_merges:
        filtered_commits = []
        for commit in unique_commits:
            if commit["message"].casefold().startswith(MERGE_COMMIT_PREFIXES):
                merge_commits_skipped += 1
                continue
            filtered_commits.append(commit)
        unique_commits = filtered_commits

    unique_commits.sort(
        key=lambda commit: commit.get("committed_at") or "",
        reverse=True,
    )
    extra_commits = [
        commit
        for commit in unique_commits[:TOP_COMMITS_LIMIT]
        if commit["source_index"] > 0
    ]
    filtered_commits = []
    squash_duplicate_oids: set[str] = set()
    for commit in unique_commits[:TOP_COMMITS_LIMIT]:
        is_default_source = commit["source_index"] == 0
        is_squash_duplicate = is_default_source and any(
            commit["repo"] == extra["repo"]
            and _is_near_duplicate(commit["message"], extra["message"])
            for extra in extra_commits
        )
        if is_squash_duplicate:
            squash_duplicates_removed += 1
            squash_duplicate_oids.add(commit["oid"])

    filtered_commits = [
        commit for commit in unique_commits if commit["oid"] not in squash_duplicate_oids
    ]

    filtered_commits.sort(key=lambda commit: commit.get("committed_at") or "", reverse=True)
    commits = [
        {key: value for key, value in commit.items() if key not in ("oid", "source_index")}
        for commit in filtered_commits
    ]
    _debug_commit_counts(
        source_counts,
        duplicates_removed,
        merge_commits_skipped,
        not_authored_dropped,
        squash_duplicates_removed,
    )
    logger.info(
        "Scanned %d repositories; collected %d commits; keeping top %d",
        repos_fetched,
        len(commits),
        TOP_COMMITS_LIMIT,
    )
    return commits[:TOP_COMMITS_LIMIT]


def fetch_pull_requests(
    session: requests.Session,
    login: str,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Fetch all authored PRs via paginated GraphQL search for counts and latest 10."""
    search_query = f"author:{login} type:pr sort:created-desc"
    after: Optional[str] = None
    all_prs: list[dict[str, Any]] = []
    merged_count = 0
    open_count = 0
    closed_count = 0
    page = 0

    while True:
        page += 1
        data = run_graphql(
            session,
            PRS_SEARCH_QUERY,
            {
                "query": search_query,
                "first": 100,
                "after": after,
            },
        )
        search_node = data.get("search")
        if not search_node:
            break

        nodes = search_node.get("nodes") or []
        for pr in nodes:
            if not pr or "title" not in pr:
                continue
            is_merged = bool(pr.get("merged")) or pr.get("state") == "MERGED"
            raw_state = str(pr.get("state") or "OPEN").upper()
            display_state = "MERGED" if is_merged else raw_state

            if display_state == "MERGED":
                merged_count += 1
            elif display_state == "OPEN":
                open_count += 1
            else:
                closed_count += 1

            repo_info = pr.get("repository") or {}
            all_prs.append(
                {
                    "title": clean_text(pr.get("title") or ""),
                    "url": pr.get("url") or "",
                    "state": display_state,
                    "created_at": pr.get("createdAt") or "",
                    "merged_at": pr.get("mergedAt") or "",
                    "additions": int(pr.get("additions") or 0),
                    "deletions": int(pr.get("deletions") or 0),
                    "repo": repo_info.get("nameWithOwner") or "unknown/repo",
                    "is_private": bool(repo_info.get("isPrivate")),
                }
            )

        page_info = search_node["pageInfo"]
        if not page_info.get("hasNextPage") or page >= 10:
            if page >= 10 and page_info.get("hasNextPage"):
                logger.warning(
                    "GitHub search API 1,000-result pagination cap reached; counts reflect first 1,000 PRs."
                )
            break
        after = page_info.get("endCursor")

    all_prs.sort(key=lambda p: p.get("created_at") or "", reverse=True)
    counts = {
        "total": len(all_prs),
        "merged": merged_count,
        "open": open_count,
        "closed": closed_count,
    }
    logger.info("Fetched %d PRs (%s)", len(all_prs), counts)
    return counts, all_prs[:TOP_PRS_LIMIT]


def fetch_profile_data(username: str, max_repos: int) -> dict[str, Any]:
    """Fetch complete profile dataset from GitHub GraphQL API v4."""
    token = get_auth_token()
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": f"github-profile-readme-updater/{username}",
        }
    )

    now_utc = datetime.now(timezone.utc)
    logger.info("Fetching profile & trailing-year contributions for %s", username)
    base_data = run_graphql(session, USER_PROFILE_QUERY, {"login": username})
    user = base_data.get("user")
    if not user:
        raise GitHubAPIError(f"GitHub user {username!r} not found.")

    user_id = user["id"]
    coll_last_year = user["contributionsCollection"]
    calendar_last_year = coll_last_year["contributionCalendar"]

    all_time = fetch_all_time_contributions(
        session=session,
        login=username,
        created_at_iso=user["createdAt"],
        now_utc=now_utc,
    )
    recent_commits = fetch_recent_commits(
        session=session,
        login=username,
        user_id=user_id,
        max_repos=max_repos,
    )
    pr_counts, recent_prs = fetch_pull_requests(session=session, login=username)

    weeks = []
    for week in calendar_last_year["weeks"]:
        days = [
            {
                "date": day["date"],
                "count": int(day["contributionCount"] or 0),
                "weekday": int(day["weekday"]),
            }
            for day in week["contributionDays"]
        ]
        weeks.append({"days": days})

    # Keep the latest 52 weeks for the heatmap grid.
    weeks = weeks[-52:]

    return {
        "username": user["login"],
        "display_name": clean_text(user.get("name") or user["login"]),
        "created_at": user["createdAt"],
        "synced_at": format_utc_now(),
        "stats": {
            "contributions_last_year": int(calendar_last_year["totalContributions"] or 0),
            "contributions_all_time": all_time["total_contributions_all_time"],
            "commits_last_year": int(coll_last_year.get("totalCommitContributions") or 0),
            "commits_all_time": all_time["total_commits_all_time"],
            "prs_total": pr_counts["total"],
            "prs_merged": pr_counts["merged"],
            "prs_open": pr_counts["open"],
            "prs_closed": pr_counts["closed"],
            "current_streak": all_time["current_streak"],
            "longest_streak": all_time["longest_streak"],
        },
        "calendar_weeks": weeks,
        "commits": recent_commits,
        "prs": recent_prs,
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temporary file and atomically replace target path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp_path, path)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for fetching GitHub data into data/data.json."""
    parser = argparse.ArgumentParser(description="Fetch GitHub profile data via GraphQL.")
    parser.add_argument("--username", help="Override GitHub username (defaults to GH_USERNAME / repo owner)")
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "data" / "data.json",
        help="Output JSON path (default: data/data.json)",
    )
    parser.add_argument(
        "--max-repos",
        type=int,
        default=int(os.environ.get("GH_MAX_REPOS", DEFAULT_MAX_REPOS)),
        help=f"Number of recently pushed repos to scan for commits (default: {DEFAULT_MAX_REPOS})",
    )
    args = parser.parse_args(argv)

    try:
        username = resolve_username(args.username, repo_root=REPO_ROOT)
        payload = fetch_profile_data(username=username, max_repos=max(1, args.max_repos))
        write_json_atomic(args.output, payload)
        logger.info("Successfully wrote profile data to %s", args.output)
        return 0
    except Exception as exc:
        logger.error("Failed to fetch GitHub data (%s).", type(exc).__name__)
        logger.error("Existing generated files and cache were left untouched.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
