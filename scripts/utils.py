"""Utility functions for text sanitization, XML validation, dates, and privacy."""

from __future__ import annotations

import os
import re
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from xml.sax.saxutils import escape as _sax_escape

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# XML 1.0 forbids 0x00-0x08, 0x0B-0x0C, 0x0E-0x1F, and 0x7F-0x9F (C1 controls).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WHITESPACE_RE = re.compile(r"\s+")
_GITHUB_REMOTE_RE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/[^/\s]+?(?:\.git)?$")

MASKED_REPO = "private/████"
MASKED_TEXT = "[classified]"


def strip_control_chars(text: Optional[str]) -> str:
    """Remove ANSI escape sequences and illegal XML control characters."""
    if not text:
        return ""
    cleaned = _ANSI_RE.sub("", str(text))
    cleaned = _CONTROL_RE.sub("", cleaned)
    # Remove lone surrogates if any exist.
    return cleaned.encode("utf-8", errors="ignore").decode("utf-8", errors="ignore")


def clean_text(text: Optional[str]) -> str:
    """Strip control characters and collapse whitespace into single spaces."""
    stripped = strip_control_chars(text)
    return _WHITESPACE_RE.sub(" ", stripped).strip()


def first_line(text: Optional[str]) -> str:
    """Return the sanitized first line of a multi-line message."""
    if not text:
        return ""
    raw_lines = str(text).splitlines()
    if not raw_lines:
        return ""
    return clean_text(raw_lines[0])


def xml_escape(text: Optional[str]) -> str:
    """Sanitize and XML-escape text for safe embedding in SVG/XML."""
    cleaned = strip_control_chars(text)
    return _sax_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


def _char_display_width(ch: str) -> int:
    """Estimate monospace column width for a Unicode codepoint."""
    if unicodedata.category(ch) in ("Mn", "Mc", "Cf"):
        return 0
    if ord(ch) >= 0x1F000 or unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def truncate(text: Optional[str], max_cols: int, ellipsis: str = "...") -> str:
    """Truncate text to fit within ``max_cols`` estimated monospace columns."""
    cleaned = clean_text(text)
    if max_cols <= 0:
        return ""

    total_width = sum(_char_display_width(ch) for ch in cleaned)
    if total_width <= max_cols:
        return cleaned

    ellipsis_width = sum(_char_display_width(ch) for ch in ellipsis)
    budget = max(0, max_cols - ellipsis_width)
    out: list[str] = []
    used = 0
    for ch in cleaned:
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + ellipsis


def parse_iso_datetime(iso_str: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if not iso_str:
        return None
    normalized = iso_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_date(iso_str: Optional[str], fmt: str = "%Y-%m-%d") -> str:
    """Format an ISO-8601 date string, returning 'unknown' on parse failure."""
    dt = parse_iso_datetime(iso_str)
    if dt is None:
        return "unknown"
    return dt.strftime(fmt)


def format_utc_now() -> str:
    """Return the current UTC timestamp formatted for display."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def format_number(value: int) -> str:
    """Format an integer with thousands separators."""
    return f"{int(value):,}"


def get_private_display() -> str:
    """Return validated PRIVATE_DISPLAY mode ('masked' or 'full')."""
    mode = os.environ.get("PRIVATE_DISPLAY", "masked").strip().lower()
    if mode not in ("masked", "full"):
        raise ValueError(
            f"Invalid PRIVATE_DISPLAY={mode!r}; expected 'masked' or 'full'."
        )
    return mode


def mask_item(
    repo: str,
    title: str,
    url: str,
    is_private: bool,
    private_display: str,
) -> tuple[str, str, str]:
    """Apply privacy masking to repo name, title/message, and URL when required."""
    if is_private and private_display != "full":
        return MASKED_REPO, MASKED_TEXT, ""
    return clean_text(repo), clean_text(title), clean_text(url)


def resolve_username(explicit: Optional[str] = None, repo_root: Optional[Path] = None) -> str:
    """Resolve the GitHub username from CLI, environment, or git origin remote."""
    candidates = [
        explicit,
        os.environ.get("GH_USERNAME"),
        os.environ.get("GITHUB_REPOSITORY_OWNER"),
    ]
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in gh_repo:
        candidates.append(gh_repo.split("/", 1)[0])

    for candidate in candidates:
        if candidate and candidate.strip():
            return candidate.strip()

    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo_root or Path.cwd()),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            match = _GITHUB_REMOTE_RE.search(proc.stdout.strip())
            if match:
                return match.group("owner")
    except OSError:
        pass

    raise RuntimeError(
        "Could not determine GitHub username. Set GH_USERNAME in environment."
    )


def validate_svg_xml(svg_content: str, label: str = "svg") -> None:
    """Parse generated SVG content with xml.etree to ensure well-formed XML."""
    try:
        root = ET.fromstring(svg_content)
    except ET.ParseError as exc:
        raise ValueError(f"Generated {label} is not valid XML: {exc}") from exc

    local_tag = root.tag.split("}", 1)[-1]
    if local_tag != "svg":
        raise ValueError(f"Generated {label} root element is <{local_tag}>, expected <svg>")
