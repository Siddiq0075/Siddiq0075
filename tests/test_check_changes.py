from __future__ import annotations

import hashlib
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scripts.check_changes as check_changes
from scripts.check_changes import (
    create_fingerprint,
    fetch_activity_fingerprint,
    fingerprint_changed,
)


class TestFingerprintComparison(unittest.TestCase):
    def setUp(self) -> None:
        self.fingerprint = create_fingerprint(12, 3, "2026-12-01T10:00:00Z", "456")

    def _run_check(self, stored_fingerprint: str) -> tuple[int, str]:
        with TemporaryDirectory() as directory:
            stored_path = Path(directory) / "fingerprint.txt"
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


if __name__ == "__main__":
    unittest.main()
