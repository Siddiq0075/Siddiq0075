from __future__ import annotations

import hashlib
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

import scripts.check_changes as check_changes
from scripts.check_changes import (
    ActivityRequestError,
    create_fingerprint,
    fetch_activity_fingerprint,
    fingerprint_changed,
)


class TestFingerprintComparison(unittest.TestCase):
    def setUp(self) -> None:
        self.fingerprint = create_fingerprint(12, 3, "2026-12-01T10:00:00Z", "456")

    def _run_check(self, stored_fingerprint: str | None) -> tuple[int, str]:
        with TemporaryDirectory() as directory:
            stored_path = Path(directory) / "fingerprint.txt"
            if stored_fingerprint is not None:
                stored_path.write_text(stored_fingerprint, encoding="utf-8")
            output = StringIO()
            with (
                patch.dict(
                    os.environ,
                    {
                        "GH_STATS_TOKEN": "test-token",
                        "GH_USERNAME": "Siddiq0075",
                        "GITHUB_OUTPUT": "",
                    },
                ),
                patch.object(
                    check_changes,
                    "fetch_activity_fingerprint",
                    return_value=(self.fingerprint, 12, 3),
                ),
                redirect_stdout(output),
            ):
                result = check_changes.main(["--stored-fingerprint-file", str(stored_path)])
            return result, output.getvalue()

    def test_unchanged_fingerprint_skips(self) -> None:
        result, output = self._run_check(self.fingerprint)
        self.assertEqual(result, 0)
        self.assertIn("changed=false", output)
        self.assertIn("No changes detected, skipping rebuild", output)
        self.assertNotIn("2026-12-01T10:00:00Z", output)
        self.assertNotIn("event:456", output)

    def test_changed_fingerprint_rebuilds(self) -> None:
        different_fingerprint = hashlib.sha256(b"different activity").hexdigest()
        result, output = self._run_check(different_fingerprint)
        self.assertEqual(result, 0)
        self.assertIn("changed=true", output)
        self.assertIn("Changes detected; rebuilding", output)

    def test_missing_or_malformed_fingerprint_rebuilds(self) -> None:
        self.assertTrue(fingerprint_changed(self.fingerprint, None))
        self.assertTrue(fingerprint_changed(self.fingerprint, "not-a-hash"))
        result, output = self._run_check(None)
        self.assertEqual(result, 0)
        self.assertIn("changed=true", output)
        self.assertIn(f"fingerprint={self.fingerprint}", output)

    def test_second_check_with_same_fingerprint_skips(self) -> None:
        result, output = self._run_check(self.fingerprint)
        self.assertEqual(result, 0)
        self.assertIn("changed=false", output)
        self.assertIn("No changes detected, skipping rebuild", output)

    def test_check_failure_logs_safe_source_and_http_details(self) -> None:
        output = StringIO()
        error = ActivityRequestError(
            ("events",),
            "HTTPError",
            403,
            "Resource not accessible by integration",
        )
        with (
            patch.dict(
                os.environ,
                {
                    "GH_STATS_TOKEN": "never-log-this-token",
                    "GH_USERNAME": "Siddiq0075",
                    "GITHUB_OUTPUT": "",
                },
            ),
            patch.object(check_changes, "fetch_activity_fingerprint", side_effect=error),
            redirect_stderr(output),
        ):
            result = check_changes.main([])

        self.assertEqual(result, 1)
        self.assertIn("events", output.getvalue())
        self.assertIn("exception=HTTPError", output.getvalue())
        self.assertIn("HTTP status=403", output.getvalue())
        self.assertIn("API message=Resource not accessible by integration", output.getvalue())
        self.assertNotIn("never-log-this-token", output.getvalue())


class TestActivityFingerprint(unittest.TestCase):
    def test_uses_two_api_calls_and_hashes_activity(self) -> None:
        graphql_response = {
            "data": {
                "user": {"contributionsCollection": {"totalContributions": 12}},
                "search": {
                    "issueCount": 3,
                    "nodes": [{"updatedAt": "2026-12-01T10:00:00Z"}],
                },
            }
        }
        responses = [
            BytesIO(json.dumps(graphql_response).encode("utf-8")),
            BytesIO(json.dumps([{"id": "456"}]).encode("utf-8")),
        ]

        with patch("scripts.check_changes.urlopen", side_effect=responses) as mocked_urlopen:
            fingerprint, contributions, pull_requests = fetch_activity_fingerprint(
                "token",
                "Siddiq0075",
                datetime(2026, 12, 26, tzinfo=timezone.utc),
            )

        expected = hashlib.sha256(
            b"contrib:12|prs:3|pr_updated:2026-12-01T10:00:00Z|event:456"
        ).hexdigest()
        self.assertEqual(fingerprint, expected)
        self.assertEqual((contributions, pull_requests), (12, 3))
        self.assertEqual(mocked_urlopen.call_count, 2)
        graphql_request = mocked_urlopen.call_args_list[0].args[0]
        request_body = json.loads(graphql_request.data)
        self.assertIn("author:Siddiq0075 type:pr sort:updated-desc", request_body["variables"]["prQuery"])
        self.assertNotIn("orderBy", request_body["query"])

    def test_events_404_uses_empty_event_value(self) -> None:
        graphql_response = {
            "data": {
                "user": {"contributionsCollection": {"totalContributions": 12}},
                "search": {
                    "issueCount": 1,
                    "nodes": [{"updatedAt": "2026-12-01T10:00:00Z"}],
                },
            }
        }
        events_error = HTTPError(
            "https://api.github.com/users/Siddiq0075/events?per_page=1",
            404,
            "Not Found",
            None,
            BytesIO(b'{"message":"Not Found"}'),
        )

        with patch(
            "scripts.check_changes.urlopen",
            side_effect=[BytesIO(json.dumps(graphql_response).encode("utf-8")), events_error],
        ):
            fingerprint, contributions, pull_requests = fetch_activity_fingerprint(
                "token",
                "Siddiq0075",
                datetime(2026, 12, 26, tzinfo=timezone.utc),
            )

        expected = create_fingerprint(12, 1, "2026-12-01T10:00:00Z", "none")
        self.assertEqual(fingerprint, expected)
        self.assertEqual((contributions, pull_requests), (12, 1))

    def test_no_events_uses_empty_event_value(self) -> None:
        graphql_response = {
            "data": {
                "user": {"contributionsCollection": {"totalContributions": 12}},
                "search": {"issueCount": 0, "nodes": []},
            }
        }

        with patch(
            "scripts.check_changes.urlopen",
            side_effect=[
                BytesIO(json.dumps(graphql_response).encode("utf-8")),
                BytesIO(b"[]"),
            ],
        ):
            fingerprint, contributions, pull_requests = fetch_activity_fingerprint(
                "token",
                "Siddiq0075",
                datetime(2026, 12, 26, tzinfo=timezone.utc),
            )

        self.assertEqual(fingerprint, create_fingerprint(12, 0, "none", "none"))
        self.assertEqual((contributions, pull_requests), (12, 0))

    def test_empty_graphql_sources_use_empty_fingerprint_values(self) -> None:
        responses = [
            BytesIO(
                json.dumps(
                    {
                        "data": {},
                        "errors": [
                            {"path": ["user", "contributionsCollection"]},
                            {"path": ["search"]},
                        ],
                    }
                ).encode("utf-8")
            ),
            BytesIO(b"[]"),
        ]

        with patch("scripts.check_changes.urlopen", side_effect=responses):
            fingerprint, contributions, pull_requests = fetch_activity_fingerprint(
                "token",
                "Siddiq0075",
                datetime(2026, 12, 26, tzinfo=timezone.utc),
            )

        self.assertEqual(fingerprint, create_fingerprint(0, 0, "none", "none"))
        self.assertEqual((contributions, pull_requests), (0, 0))

    def test_http_error_retains_status_and_sanitizes_sensitive_text(self) -> None:
        error = HTTPError(
            "https://api.github.com/graphql",
            401,
            "Unauthorized",
            None,
            BytesIO(
                json.dumps(
                    {
                        "message": (
                            "Bad credentials for never-log-this-token "
                            "private-repo/internal \"Confidential title\" "
                            "'Private issue message'"
                        )
                    }
                ).encode("utf-8")
            ),
        )

        with patch("scripts.check_changes.urlopen", side_effect=error):
            with self.assertRaises(ActivityRequestError) as raised:
                fetch_activity_fingerprint("never-log-this-token", "Siddiq0075")

        self.assertEqual(raised.exception.exception_class, "HTTPError")
        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(raised.exception.sources, ("contributions", "PR search"))
        self.assertNotIn("never-log-this-token", raised.exception.api_message)
        self.assertNotIn("private-repo", raised.exception.api_message)
        self.assertNotIn("Confidential title", raised.exception.api_message)
        self.assertNotIn("Private issue message", raised.exception.api_message)


if __name__ == "__main__":
    unittest.main()
