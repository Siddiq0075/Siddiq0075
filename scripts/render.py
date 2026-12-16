#!/usr/bin/env python3
"""Render anime-hacker SVG sections from GitHub data and inject them into README.md."""

from __future__ import annotations

import argparse
import base64
import difflib
import io
import json
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.utils import (  # noqa: E402
    clean_text,
    first_line,
    format_date,
    format_number,
    format_utc_now,
    get_private_display,
    mask_item,
    truncate,
    validate_svg_xml,
)

# ---------------------------------------------------------------------------
# Static Profile & Terminal Text Configuration (edit these values directly)
# ---------------------------------------------------------------------------
# Header tagline can also be overridden at runtime via the PROFILE_TAGLINE env var.
DEFAULT_HEADER_TAGLINE = "Full-Stack Engineer // Cloud & Systems Automation"
HEADER_STATUS_LINE = "SUPER SAIYAN ROSE // READY TO SHIP"
TERMINAL_HOST = "root@goku-black"
TERMINAL_OS_BADGE = "[ROSE-OS v2.4]"
HEADER_NODE_LINE = "NODE: GITHUB-GRAPHQL // ENCRYPTION: ROSE-CIPHER // LIVE TELEMETRY"
FOOTER_STATUS_LABEL = "SYSTEM ONLINE"
FOOTER_META_LABEL = "// TELEMETRY DAEMON ACTIVE"

TEMPLATES_DIR = Path(__file__).resolve().parent / "svg_templates"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "assets" / "generated"
DEFAULT_DATA_PATH = REPO_ROOT / "data" / "data.json"
DEFAULT_README_PATH = REPO_ROOT / "README.md"

MAX_AVATAR_WIDTH = 320
MAX_AVATAR_BYTES = 60 * 1024
MAX_HEADER_SVG_BYTES = 200 * 1024
MAX_SECTION_SVG_BYTES = 150 * 1024

SECTION_ORDER = ("HEADER", "STATS", "CONTRIBUTIONS", "COMMITS", "PRS", "FOOTER")
LAST_SYNCED_RE = re.compile(r"LAST SYNCED:\s*([^<]+)<")

HEATMAP_PALETTE = [
    ("#161622", "#232336"),  # Level 0
    ("#4a153b", "#641c50"),  # Level 1
    ("#8b2266", "#a62b7b"),  # Level 2
    ("#d63384", "#ff4fa3"),  # Level 3
    ("#ff2d95", "#ff85c2"),  # Level 4
]

PR_BADGE_STYLES = {
    "MERGED": ("#8b5cf6", "#1d1433"),
    "OPEN": ("#00ff9c", "#0a261c"),
    "CLOSED": ("#ff2d95", "#2b1020"),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("render")


def create_jinja_env() -> Environment:
    """Create a Jinja2 environment with strict XML autoescaping enabled."""
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(
            enabled_extensions=("svg", "xml", "j2"),
            default_for_string=True,
            default=True,
        ),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def find_avatar_path(repo_root: Path) -> Optional[Path]:
    """Locate assets/face.png or assets/face.webp if present."""
    for name in ("face.png", "face.webp"):
        candidate = repo_root / "assets" / name
        if candidate.is_file():
            return candidate
    return None


def encode_avatar_data_uri(avatar_path: Optional[Path]) -> Optional[str]:
    """Resize and compress avatar image to <=320px wide and <=60KB as a data URI."""
    if avatar_path is None:
        logger.warning(
            "assets/face.png (or assets/face.webp) is missing; rendering hooded SVG fallback silhouette."
        )
        return None

    try:
        with Image.open(avatar_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )

            def _resize(src: Image.Image, max_w: int) -> Image.Image:
                copy_img = src.copy()
                if copy_img.width > max_w:
                    new_h = max(1, round(copy_img.height * (max_w / copy_img.width)))
                    copy_img = copy_img.resize((max_w, new_h), Image.Resampling.LANCZOS)
                return copy_img

            for max_w in (MAX_AVATAR_WIDTH, 260, 220):
                resized = _resize(img, max_w)
                if has_alpha:
                    rgba = resized.convert("RGBA")
                    for colors in (256, 128):
                        buf = io.BytesIO()
                        quant = rgba.quantize(colors=colors, method=Image.Quantize.FASTOCTREE)
                        quant.save(buf, format="PNG", optimize=True)
                        if len(buf.getvalue()) <= MAX_AVATAR_BYTES:
                            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                            logger.info(
                                "Embedded %s as PNG (%dx%d, %.1f KB)",
                                avatar_path.name,
                                rgba.width,
                                rgba.height,
                                len(buf.getvalue()) / 1024,
                            )
                            return f"data:image/png;base64,{b64}"

                    for quality in (82, 70, 58):
                        buf = io.BytesIO()
                        rgba.save(buf, format="WEBP", quality=quality, method=6)
                        if len(buf.getvalue()) <= MAX_AVATAR_BYTES:
                            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                            logger.info(
                                "Embedded %s as WebP (%dx%d, %.1f KB)",
                                avatar_path.name,
                                rgba.width,
                                rgba.height,
                                len(buf.getvalue()) / 1024,
                            )
                            return f"data:image/webp;base64,{b64}"
                else:
                    rgb = resized.convert("RGB")
                    for quality in (85, 76, 66, 54):
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                        if len(buf.getvalue()) <= MAX_AVATAR_BYTES:
                            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                            logger.info(
                                "Embedded %s as JPEG (%dx%d, %.1f KB)",
                                avatar_path.name,
                                rgb.width,
                                rgb.height,
                                len(buf.getvalue()) / 1024,
                            )
                            return f"data:image/jpeg;base64,{b64}"

            # Final fallback if image remained above 60 KB.
            fallback_rgb = _resize(img, 200).convert("RGB")
            buf = io.BytesIO()
            fallback_rgb.save(buf, format="JPEG", quality=45, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            logger.warning(
                "Avatar %s compressed aggressively to %.1f KB",
                avatar_path.name,
                len(buf.getvalue()) / 1024,
            )
            return f"data:image/jpeg;base64,{b64}"
    except Exception as exc:
        logger.warning("Failed to load avatar %s (%s); using SVG fallback silhouette.", avatar_path, exc)
        return None


def load_profile_data(data_path: Path) -> dict[str, Any]:
    """Load and validate real GitHub profile data from data/data.json."""
    if not data_path.is_file():
        raise ValueError(
            f"Input data file not found: {data_path}. Run `python scripts/fetch_data.py` first."
        )

    raw_text = data_path.read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(
            f"Input data file is empty: {data_path}. Run `python scripts/fetch_data.py` first."
        )

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Input data file is malformed JSON ({data_path}): {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Input data file must contain a JSON object ({data_path}), got {type(data).__name__}."
        )

    username = clean_text(str(data.get("username") or ""))
    if not username:
        raise ValueError(
            f"Input data file is missing a valid 'username' field ({data_path})."
        )

    required_types: tuple[tuple[str, type], ...] = (
        ("stats", dict),
        ("calendar_weeks", list),
        ("commits", list),
        ("prs", list),
    )
    for key, expected_type in required_types:
        if key not in data or not isinstance(data[key], expected_type):
            raise ValueError(
                f"Input data file is missing or has invalid '{key}' field ({data_path}); "
                f"expected {expected_type.__name__}."
            )

    return data


def _heatmap_level(count: int, max_count: int) -> int:
    """Map contribution count to palette level 0..4."""
    if count <= 0:
        return 0
    if max_count <= 4:
        return min(4, count)
    ratio = count / max_count
    if ratio <= 0.25:
        return 1
    if ratio <= 0.50:
        return 2
    if ratio <= 0.75:
        return 3
    return 4


def render_header_svg(
    env: Environment,
    data: dict[str, Any],
    avatar_data_uri: Optional[str],
) -> str:
    """Render header.svg with terminal typing animation and embedded avatar."""
    username = clean_text(data["username"])
    tagline = clean_text(os.environ.get("PROFILE_TAGLINE") or DEFAULT_HEADER_TAGLINE)
    status_line = clean_text(HEADER_STATUS_LINE)
    # Approximate horizontal cursor offset for 12px monospace font.
    cursor_x = min(538, round(26 + (2 + len(status_line)) * 7.25 + 6))

    template = env.get_template("header.svg.j2")
    return template.render(
        alt_text=f"{username} — Anime Hacker Terminal Header",
        terminal_host=TERMINAL_HOST,
        terminal_os_badge=TERMINAL_OS_BADGE,
        header_node_line=HEADER_NODE_LINE,
        username=truncate(username, 28),
        tagline=truncate(tagline, 56),
        status_line=truncate(status_line, 52),
        cursor_x=cursor_x,
        avatar_data_uri=avatar_data_uri,
    )


def render_stats_svg(env: Environment, data: dict[str, Any]) -> str:
    """Render stats.svg with 5 telemetry cards."""
    stats = data.get("stats") or {}
    cards = [
        {
            "x": 16,
            "label": "CONTRIBUTIONS",
            "value": format_number(int(stats.get("contributions_last_year") or 0)),
            "sub": f"ALL-TIME: {format_number(int(stats.get('contributions_all_time') or 0))}",
            "sub_class": "card-sub",
            "accent": "#ff4fa3",
        },
        {
            "x": 171,
            "label": "TOTAL COMMITS",
            "value": format_number(int(stats.get("commits_all_time") or 0)),
            "sub": f"LAST 12M: {format_number(int(stats.get('commits_last_year') or 0))}",
            "sub_class": "card-sub-purple",
            "accent": "#8b5cf6",
        },
        {
            "x": 326,
            "label": "PULL REQUESTS",
            "value": format_number(int(stats.get("prs_total") or 0)),
            "sub": (
                f"M:{int(stats.get('prs_merged') or 0)} "
                f"O:{int(stats.get('prs_open') or 0)} "
                f"C:{int(stats.get('prs_closed') or 0)}"
            ),
            "sub_class": "card-sub-green",
            "accent": "#00ff9c",
        },
        {
            "x": 481,
            "label": "CURRENT STREAK",
            "value": f"{int(stats.get('current_streak') or 0)}d",
            "sub": "ACTIVE MOMENTUM",
            "sub_class": "card-sub",
            "accent": "#ff2d95",
        },
        {
            "x": 636,
            "label": "LONGEST STREAK",
            "value": f"{int(stats.get('longest_streak') or 0)}d",
            "sub": "ALL-TIME PEAK",
            "sub_class": "card-sub-purple",
            "accent": "#8b5cf6",
        },
    ]

    template = env.get_template("stats.svg.j2")
    return template.render(
        alt_text="GitHub Telemetry Stats: Contributions, Commits, PRs, and Streaks",
        terminal_host=TERMINAL_HOST,
        cards=cards,
    )


def render_contributions_svg(env: Environment, data: dict[str, Any]) -> str:
    """Render contributions.svg with 52-week rose-scale heatmap and wave animation."""
    weeks = (data.get("calendar_weeks") or [])[-52:]
    all_counts = [
        int(day.get("count") or 0)
        for week in weeks
        for day in (week.get("days") or [])
    ]
    max_count = max(all_counts) if all_counts else 0

    cells: list[dict[str, Any]] = []
    month_labels: list[dict[str, Any]] = []
    last_month: Optional[int] = None
    last_label_week = -10

    for week_idx, week in enumerate(weeks):
        days = week.get("days") or []
        if days:
            first_date_str = days[0].get("date") or ""
            try:
                dt = datetime.strptime(first_date_str, "%Y-%m-%d")
                if dt.month != last_month and (week_idx - last_label_week) >= 3:
                    month_labels.append(
                        {"x": 52 + week_idx * 14, "label": dt.strftime("%b")}
                    )
                    last_month = dt.month
                    last_label_week = week_idx
            except ValueError:
                pass

        for day in days:
            weekday = int(day.get("weekday") or 0)
            count = int(day.get("count") or 0)
            level = _heatmap_level(count, max_count)
            fill, stroke = HEATMAP_PALETTE[level]
            delay = round(week_idx * 0.022 + weekday * 0.03, 3)
            cells.append(
                {
                    "x": 52 + week_idx * 14,
                    "y": 78 + weekday * 14,
                    "color": fill,
                    "stroke": stroke,
                    "date": clean_text(day.get("date") or ""),
                    "count": count,
                    "delay": delay,
                }
            )

    stats = data.get("stats") or {}
    total_last_year = format_number(int(stats.get("contributions_last_year") or sum(all_counts)))
    template = env.get_template("contributions.svg.j2")
    return template.render(
        alt_text=f"52-Week Contribution Heatmap ({total_last_year} contributions)",
        terminal_host=TERMINAL_HOST,
        total_last_year=total_last_year,
        month_labels=month_labels,
        cells=cells,
        peak_day_count=max_count,
        legend_colors=[pair[0] for pair in HEATMAP_PALETTE],
    )


def prepare_commit_items(
    raw_commits: list[dict[str, Any]],
    private_display: str,
) -> list[dict[str, Any]]:
    """Sanitize, mask, and format commits for SVG and README rendering."""
    prepared: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_commits[:12]):
        is_private = bool(item.get("is_private"))
        masked = is_private and private_display != "full"
        repo_raw = str(item.get("repo") or "unknown/repo")
        msg_raw = first_line(str(item.get("message") or ""))
        url_raw = str(item.get("url") or "")

        repo_safe, msg_safe, url_safe = mask_item(
            repo=repo_raw,
            title=msg_raw,
            url=url_raw,
            is_private=is_private,
            private_display=private_display,
        )
        prepared.append(
            {
                "date": format_date(item.get("committed_at")),
                "repo": truncate(repo_safe, 26),
                "repo_full": truncate(repo_safe, 60),
                "message": truncate(msg_safe or "(no message)", 56),
                "message_full": truncate(msg_safe or "(no message)", 90),
                "url": url_safe,
                "masked": masked,
                "y": 87 + idx * 24,
                "delay": round(0.05 + idx * 0.07, 2),
            }
        )
    return prepared


def render_commits_svg(
    env: Environment,
    commits: list[dict[str, Any]],
    private_display: str,
) -> str:
    """Render commits.svg showing latest 12 commits across all repos."""
    template = env.get_template("commits.svg.j2")
    return template.render(
        alt_text="Latest 12 Commits Across Repositories",
        terminal_host=TERMINAL_HOST,
        commits=commits,
        privacy_mode=private_display,
    )


def prepare_pr_items(
    raw_prs: list[dict[str, Any]],
    private_display: str,
) -> list[dict[str, Any]]:
    """Sanitize, mask, and format pull requests for SVG and README rendering."""
    prepared: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_prs[:10]):
        is_private = bool(item.get("is_private"))
        masked = is_private and private_display != "full"
        state = str(item.get("state") or "OPEN").upper()
        if state not in PR_BADGE_STYLES:
            state = "CLOSED"
        badge_color, badge_bg = PR_BADGE_STYLES[state]

        repo_safe, title_safe, url_safe = mask_item(
            repo=str(item.get("repo") or "unknown/repo"),
            title=str(item.get("title") or "(untitled)"),
            url=str(item.get("url") or ""),
            is_private=is_private,
            private_display=private_display,
        )

        repo_disp = truncate(repo_safe, 34)
        title_disp = truncate(title_safe, 64)
        if state == "MERGED" and item.get("merged_at"):
            date_label = "MERGED"
            date_str = format_date(item.get("merged_at"))
        else:
            date_label = "CREATED"
            date_str = format_date(item.get("created_at"))

        # Position date cleanly after repo name without colliding with +/- diff stats.
        date_x = min(430, max(195, round(30 + len(repo_disp) * 6.5 + 14)))
        prepared.append(
            {
                "title": title_disp,
                "title_full": truncate(title_safe, 100),
                "repo": repo_disp,
                "repo_full": truncate(repo_safe, 60),
                "url": url_safe,
                "state": state,
                "badge_color": badge_color,
                "badge_bg": badge_bg,
                "date_label": date_label,
                "date": date_str,
                "date_x": date_x,
                "additions": format_number(int(item.get("additions") or 0)),
                "deletions": format_number(int(item.get("deletions") or 0)),
                "masked": masked,
                "y": 60 + idx * 41,
                "delay": round(0.05 + idx * 0.06, 2),
            }
        )
    return prepared


def render_prs_svg(
    env: Environment,
    data: dict[str, Any],
    prs: list[dict[str, Any]],
) -> str:
    """Render prs.svg showing latest 10 PR cards and aggregate counts."""
    stats = data.get("stats") or {}
    summary = {
        "total": format_number(int(stats.get("prs_total") or len(prs))),
        "merged": format_number(int(stats.get("prs_merged") or 0)),
        "open": format_number(int(stats.get("prs_open") or 0)),
        "closed": format_number(int(stats.get("prs_closed") or 0)),
    }
    template = env.get_template("prs.svg.j2")
    return template.render(
        alt_text="Pull Request History (Latest 10 PRs)",
        terminal_host=TERMINAL_HOST,
        summary=summary,
        prs=prs,
    )


def render_footer_svg(env: Environment, synced_at: str) -> str:
    """Render footer.svg with SYSTEM ONLINE indicator and UTC sync timestamp."""
    template = env.get_template("footer.svg.j2")
    return template.render(
        alt_text=f"System Online — Last Synced {synced_at}",
        footer_status_label=FOOTER_STATUS_LABEL,
        footer_meta_label=FOOTER_META_LABEL,
        synced_at=clean_text(synced_at),
    )


def build_readme_sections(
    username: str,
    commits: list[dict[str, Any]],
    prs: list[dict[str, Any]],
) -> dict[str, str]:
    """Build markdown blocks for each README marker pair."""
    # Fallback lists must never link into (or list) the profile repo itself
    # (`<username>/<username>`): clicking through from the profile page would
    # land the visitor inside that repository instead of staying on the
    # profile. Only non-masked items from other public repos may link, and
    # only to their actual commit/PR URL.
    profile_repo = f"{username}/{username}".lower()

    def _is_profile_repo_item(item: dict[str, Any]) -> bool:
        if str(item.get("repo_full") or "").strip().lower() == profile_repo:
            return True
        url = str(item.get("url") or "").strip().lower()
        return f"github.com/{profile_repo}" in url

    def _is_linkable(item: dict[str, Any]) -> bool:
        return (
            bool(item.get("url"))
            and not item.get("masked")
            and not _is_profile_repo_item(item)
        )

    commit_lines: list[str] = []
    for item in commits:
        if _is_profile_repo_item(item):
            continue
        if not _is_linkable(item):
            commit_lines.append(
                f"- `[{item['date']}]` `{item['repo_full']}` — `{item['message_full']}`"
            )
        else:
            commit_lines.append(
                f"- `[{item['date']}]` **{item['repo_full']}** — [{item['message_full']}]({item['url']})"
            )
        if len(commit_lines) >= 5:
            break
    commit_fallback = (
        "\n".join(commit_lines) if commit_lines else "- _No recent commits indexed._"
    )

    pr_lines: list[str] = []
    for item in prs:
        if _is_profile_repo_item(item):
            continue
        diff_str = f"`+{item['additions']} / -{item['deletions']}`"
        if not _is_linkable(item):
            pr_lines.append(
                f"- `[{item['state']}]` `{item['repo_full']}` — `{item['title_full']}` ({item['date']}, {diff_str})"
            )
        else:
            pr_lines.append(
                f"- `[{item['state']}]` **{item['repo_full']}** — [{item['title_full']}]({item['url']}) ({item['date']}, {diff_str})"
            )
        if len(pr_lines) >= 5:
            break
    pr_fallback = "\n".join(pr_lines) if pr_lines else "- _No pull requests indexed._"

    return {
        "HEADER": (
            '<div align="center">\n'
            f'  <img src="assets/generated/header.svg" alt="{username} — Anime Hacker Terminal Banner" width="100%" />\n'
            "</div>"
        ),
        "STATS": (
            '<div align="center">\n'
            '  <img src="assets/generated/stats.svg" alt="GitHub Statistics: Contributions, Commits, Pull Requests, and Streaks" width="100%" />\n'
            "</div>"
        ),
        "CONTRIBUTIONS": (
            '<div align="center">\n'
            '  <img src="assets/generated/contributions.svg" alt="52-Week Contribution Activity Heatmap" width="100%" />\n'
            "</div>"
        ),
        "COMMITS": (
            '<div align="center">\n'
            '  <img src="assets/generated/commits.svg" alt="Latest 12 Commits Across All Repositories" width="100%" />\n'
            "</div>\n\n"
            "<details>\n"
            "<summary>Latest 5 Commits (plain-text fallback)</summary>\n\n"
            f"{commit_fallback}\n\n"
            "</details>"
        ),
        "PRS": (
            '<div align="center">\n'
            '  <img src="assets/generated/prs.svg" alt="Latest 10 Pull Requests History" width="100%" />\n'
            "</div>\n\n"
            "<details>\n"
            "<summary>Latest 5 Pull Requests (plain-text fallback)</summary>\n\n"
            f"{pr_fallback}\n\n"
            "</details>"
        ),
        "FOOTER": (
            '<div align="center">\n'
            '  <img src="assets/generated/footer.svg" alt="System Online — Live Sync Status" width="100%" />\n'
            "</div>"
        ),
    }


def inject_readme_markers(existing_text: str, sections: dict[str, str]) -> str:
    """Replace content inside marker pairs and append any missing marker pairs."""
    updated = existing_text
    for key in SECTION_ORDER:
        start_marker = f"<!--{key}:START-->"
        end_marker = f"<!--{key}:END-->"
        block = f"{start_marker}\n{sections[key]}\n{end_marker}"
        pattern = re.compile(
            rf"{re.escape(start_marker)}.*?{re.escape(end_marker)}",
            flags=re.DOTALL,
        )
        if pattern.search(updated):
            updated = pattern.sub(lambda _m, b=block: b, updated, count=1)
        else:
            if updated and not updated.endswith("\n"):
                updated += "\n"
            if updated:
                updated += "\n"
            updated += block + "\n"
    return updated


def validate_and_check_size(svg_text: str, filename: str) -> int:
    """Validate XML well-formedness and enforce SVG file size budgets."""
    validate_svg_xml(svg_text, label=filename)
    size_bytes = len(svg_text.encode("utf-8"))
    limit = MAX_HEADER_SVG_BYTES if filename == "header.svg" else MAX_SECTION_SVG_BYTES
    if size_bytes > limit:
        raise ValueError(
            f"{filename} exceeds size limit ({size_bytes} bytes > {limit} bytes)."
        )
    return size_bytes


def _extract_existing_synced_at(footer_path: Path) -> Optional[str]:
    """Read previous LAST SYNCED timestamp from existing footer.svg if present."""
    if not footer_path.is_file():
        return None
    try:
        content = footer_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = LAST_SYNCED_RE.search(content)
    return match.group(1).strip() if match else None


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint to render SVGs and update README markers."""
    parser = argparse.ArgumentParser(
        description="Render anime-hacker SVG sections from data/data.json and inject them into README.md."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_DATA_PATH,
        help="Input JSON data file (default: data/data.json).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for generated SVGs (default: assets/generated).",
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=DEFAULT_README_PATH,
        help="README file to inject markers into (default: README.md).",
    )
    parser.add_argument(
        "--no-readme",
        action="store_true",
        help="Skip updating README.md.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned changes and README diff without writing files.",
    )
    args = parser.parse_args(argv)

    private_display = get_private_display()
    if private_display == "full":
        logger.warning(
            "PRIVATE_DISPLAY=full is enabled! Private repo names, commit messages, PR titles, and URLs will be rendered unmasked."
        )

    try:
        data = load_profile_data(args.input)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        logger.error("Existing SVG files and README.md were left untouched.")
        return 1

    username = clean_text(data["username"])

    env = create_jinja_env()
    avatar_path = find_avatar_path(REPO_ROOT)
    avatar_uri = encode_avatar_data_uri(avatar_path)

    commits = prepare_commit_items(data.get("commits") or [], private_display)
    prs = prepare_pr_items(data.get("prs") or [], private_display)

    rendered_core: dict[str, str] = {
        "header.svg": render_header_svg(env, data, avatar_uri),
        "stats.svg": render_stats_svg(env, data),
        "contributions.svg": render_contributions_svg(env, data),
        "commits.svg": render_commits_svg(env, commits, private_display),
        "prs.svg": render_prs_svg(env, data, prs),
    }

    for fname, svg_text in rendered_core.items():
        validate_and_check_size(svg_text, fname)

    existing_readme = ""
    if args.readme.is_file():
        existing_readme = args.readme.read_text(encoding="utf-8")
    readme_sections = build_readme_sections(username, commits, prs)
    new_readme = inject_readme_markers(existing_readme, readme_sections)

    # Detect whether underlying SVGs or README changed so footer timestamp only updates on real changes.
    data_changed = False
    for fname, svg_text in rendered_core.items():
        target = args.output_dir / fname
        if not target.is_file() or target.read_text(encoding="utf-8") != svg_text:
            data_changed = True
            break
    if not args.no_readme and new_readme != existing_readme:
        data_changed = True

    footer_path = args.output_dir / "footer.svg"
    prev_synced_at = _extract_existing_synced_at(footer_path)
    if not data_changed and prev_synced_at:
        synced_at = prev_synced_at
        logger.info("No underlying profile data changed; preserving timestamp (%s).", synced_at)
    else:
        synced_at = clean_text(data.get("synced_at") or format_utc_now())

    rendered_all = dict(rendered_core)
    rendered_all["footer.svg"] = render_footer_svg(env, synced_at)
    validate_and_check_size(rendered_all["footer.svg"], "footer.svg")

    if not args.no_readme and existing_readme and new_readme != existing_readme:
        diff_lines = list(
            difflib.unified_diff(
                existing_readme.splitlines(keepends=True),
                new_readme.splitlines(keepends=True),
                fromfile=f"{args.readme.name} (before)",
                tofile=f"{args.readme.name} (after)",
            )
        )
        print("".join(diff_lines))

    if args.dry_run:
        logger.info("Dry run complete; no files were written.")
        return 0

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for fname, svg_text in rendered_all.items():
        out_path = args.output_dir / fname
        size_bytes = len(svg_text.encode("utf-8"))
        out_path.write_text(svg_text, encoding="utf-8")
        logger.info("Wrote %s (%.1f KB)", out_path, size_bytes / 1024)

    if not args.no_readme:
        args.readme.write_text(new_readme, encoding="utf-8")
        logger.info("Updated %s", args.readme)

    return 0


if __name__ == "__main__":
    sys.exit(main())
