#!/usr/bin/env python3
"""Render anime-hacker SVG sections from GitHub data and update README image markers."""

from __future__ import annotations

import argparse
import base64
import difflib
import io
import json
import logging
import math
import os
import re
import statistics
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

SNAKE_HEAD_COLOR = "#ff4fa3"
SNAKE_EYE_COLOR = "#00ff9c"
SNAKE_BODY_START_COLOR = "#ff2d95"
SNAKE_BODY_END_COLOR = "#8b5cf6"
SNAKE_TARGET_SPEED = 170.0
SNAKE_MIN_LOOP_SECONDS = 25.0
SNAKE_MAX_LOOP_SECONDS = 40.0
SNAKE_GRID_X0 = 52.0
SNAKE_GRID_Y0 = 78.0
SNAKE_CELL_SIZE = 11.0
SNAKE_CELL_STEP = 14.0
SNAKE_SEGMENT_COUNT = 7
SNAKE_SEGMENT_SPACING = 11.5

CONTRIBUTION_LEVEL_MAP = {
    "NONE": 0,
    "FIRST_QUARTILE": 1,
    "SECOND_QUARTILE": 2,
    "THIRD_QUARTILE": 3,
    "FOURTH_QUARTILE": 4,
}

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


def _fmt_num(value: float, decimals: int = 2) -> str:
    """Format a float rounded to ``decimals`` without trailing zeros."""
    rounded = round(value, decimals)
    if rounded == 0:
        return "0"
    text = f"{rounded:.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def _lerp_hex_color(start_hex: str, end_hex: str, t: float) -> str:
    """Linearly interpolate between two #RRGGBB hex colors."""
    s = start_hex.lstrip("#")
    e = end_hex.lstrip("#")
    r1, g1, b1 = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    r2, g2, b2 = int(e[0:2], 16), int(e[2:4], 16), int(e[4:6], 16)
    r = round(r1 + (r2 - r1) * t)
    g = round(g1 + (g2 - g1) * t)
    b = round(b1 + (b2 - b1) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def _assign_target_levels(raw_cells: list[dict[str, Any]]) -> None:
    """Assign 1..4 target levels from GitHub contributionLevel or count quartiles."""
    positive = [c for c in raw_cells if c["count"] > 0]
    if not positive:
        return

    unique_counts = sorted({c["count"] for c in positive})
    if len(unique_counts) == 1:
        quartile_map = {unique_counts[0]: 1}
    elif len(unique_counts) == 2:
        quartile_map = {unique_counts[0]: 1, unique_counts[1]: 4}
    elif len(unique_counts) == 3:
        quartile_map = {
            unique_counts[0]: 1,
            unique_counts[1]: 2,
            unique_counts[2]: 4,
        }
    else:
        q1, q2, q3 = statistics.quantiles(unique_counts, n=4)
        quartile_map = {}
        for val in unique_counts:
            if val <= q1:
                quartile_map[val] = 1
            elif val <= q2:
                quartile_map[val] = 2
            elif val <= q3:
                quartile_map[val] = 3
            else:
                quartile_map[val] = 4

    for cell in positive:
        raw_lvl = cell.get("contribution_level")
        if raw_lvl in CONTRIBUTION_LEVEL_MAP and CONTRIBUTION_LEVEL_MAP[raw_lvl] > 0:
            cell["target_level"] = CONTRIBUTION_LEVEL_MAP[raw_lvl]
        else:
            cell["target_level"] = quartile_map[cell["count"]]


def _build_orthogonal_path(waypoints: list[tuple[float, float]]) -> tuple[str, float]:
    """Merge consecutive collinear moves into compact H/V SVG path commands."""
    if not waypoints:
        return "", 0.0

    # Filter consecutive identical points while accumulating exact path length.
    deduped: list[tuple[float, float]] = [waypoints[0]]
    total_len = 0.0
    for pt in waypoints[1:]:
        dx = pt[0] - deduped[-1][0]
        dy = pt[1] - deduped[-1][1]
        seg_len = math.hypot(dx, dy)
        if seg_len > 1e-6:
            total_len += seg_len
            deduped.append(pt)

    # Collapse consecutive collinear same-direction moves (e.g. H then H in same direction).
    merged: list[tuple[float, float]] = [deduped[0]]
    for pt in deduped[1:]:
        if len(merged) >= 2:
            p0 = merged[-2]
            p1 = merged[-1]
            same_y = abs(p0[1] - p1[1]) < 1e-6 and abs(p1[1] - pt[1]) < 1e-6
            same_x = abs(p0[0] - p1[0]) < 1e-6 and abs(p1[0] - pt[0]) < 1e-6
            if same_y and (p1[0] - p0[0]) * (pt[0] - p1[0]) >= 0:
                merged[-1] = pt
                continue
            if same_x and (p1[1] - p0[1]) * (pt[1] - p1[1]) >= 0:
                merged[-1] = pt
                continue
        merged.append(pt)

    parts = [f"M{_fmt_num(merged[0][0], 1)} {_fmt_num(merged[0][1], 1)}"]
    for idx in range(1, len(merged)):
        px, py = merged[idx - 1]
        nx, ny = merged[idx]
        if abs(nx - px) < 1e-6:
            parts.append(f"V{_fmt_num(ny, 1)}")
        elif abs(ny - py) < 1e-6:
            parts.append(f"H{_fmt_num(nx, 1)}")
        else:
            parts.append(f"L{_fmt_num(nx, 1)} {_fmt_num(ny, 1)}")
    return "".join(parts), total_len


def _build_head_pulse_keyframes(
    hit_times: list[float],
    move_dur: float,
    glow_dur: float,
    loop_dur: float,
) -> tuple[str, str]:
    """Build strictly monotonic keyTimes/values for head pulse at targets and end glow."""
    events: list[tuple[float, float]] = [(0.0, 1.0)]
    sorted_hits = sorted({round(t, 3) for t in hit_times})

    for idx, t in enumerate(sorted_hits):
        next_t = sorted_hits[idx + 1] if idx + 1 < len(sorted_hits) else move_dur + glow_dur
        if t <= 0.0:
            events[0] = (0.0, 1.22)
            t_rest = min(0.11, next_t - 0.01)
            if t_rest > 0.03:
                events.append((t_rest, 1.0))
            continue

        t_start = max(events[-1][0] + 0.005, t)
        avail = next_t - t_start
        if avail < 0.05:
            continue
        if t_start > events[-1][0] + 0.005:
            events.append((t_start, 1.0))
        t_peak = t_start + min(0.04, avail * 0.45)
        events.append((t_peak, 1.22))
        t_rest = t_start + min(0.12, avail * 0.85)
        if t_rest > t_peak + 0.01:
            events.append((t_rest, 1.0))

    # Brief glow pulse after the final target cell.
    glow_start = max(events[-1][0] + 0.01, move_dur)
    glow_peak = glow_start + min(0.22, glow_dur * 0.45)
    glow_end = move_dur + glow_dur
    if glow_start > events[-1][0] + 0.005:
        events.append((glow_start, 1.0))
    events.append((glow_peak, 1.32))
    if glow_end > glow_peak + 0.01:
        events.append((glow_end, 1.0))
    events.append((loop_dur, 1.0))

    key_times: list[str] = []
    values: list[str] = []
    last_kt = -1.0
    for idx, (t_sec, scale) in enumerate(events):
        if idx == 0:
            kt = 0.0
        elif idx == len(events) - 1:
            kt = 1.0
        else:
            kt = round(t_sec / loop_dur, 4)
            if kt <= last_kt:
                kt = round(last_kt + 0.0002, 4)
            if kt >= 1.0:
                continue
        last_kt = kt
        key_times.append(_fmt_num(kt, 4))
        values.append(_fmt_num(scale, 2))

    return ";".join(values), ";".join(key_times)


def _build_level_ordered_snake(
    raw_cells: list[dict[str, Any]],
    snake_start: float,
) -> tuple[Optional[dict[str, Any]], dict[tuple[int, int], float], dict[int, int]]:
    """Build low-to-high level nearest-neighbour orthogonal snake path and timings."""
    targets = [c for c in raw_cells if c["count"] > 0]
    counts_by_level = {1: 0, 2: 0, 3: 0, 4: 0}
    if not targets:
        return None, {}, counts_by_level

    _assign_target_levels(raw_cells)
    for cell in targets:
        lvl = cell["target_level"]
        counts_by_level[lvl] = counts_by_level.get(lvl, 0) + 1

    half = SNAKE_CELL_SIZE / 2.0

    def _center(w: int, d: int) -> tuple[float, float]:
        return (
            SNAKE_GRID_X0 + w * SNAKE_CELL_STEP + half,
            SNAKE_GRID_Y0 + d * SNAKE_CELL_STEP + half,
        )

    cur_w, cur_d = 0, 0
    waypoints: list[tuple[float, float]] = [_center(cur_w, cur_d)]
    cum_dist = 0.0
    hit_distances: dict[tuple[int, int], float] = {}

    for lvl in (1, 2, 3, 4):
        remaining = [c for c in targets if c["target_level"] == lvl]
        while remaining:
            remaining.sort(
                key=lambda c: (
                    abs(c["week_idx"] - cur_w) + abs(c["weekday"] - cur_d),
                    c["date"] or "9999-99-99",
                    c["week_idx"],
                    c["weekday"],
                )
            )
            nxt = remaining.pop(0)
            tw, td = nxt["week_idx"], nxt["weekday"]

            if tw != cur_w:
                step_pt = _center(tw, cur_d)
                cum_dist += math.hypot(
                    step_pt[0] - waypoints[-1][0],
                    step_pt[1] - waypoints[-1][1],
                )
                waypoints.append(step_pt)
            if td != cur_d:
                end_pt = _center(tw, td)
                cum_dist += math.hypot(
                    end_pt[0] - waypoints[-1][0],
                    end_pt[1] - waypoints[-1][1],
                )
                waypoints.append(end_pt)

            hit_distances[(tw, td)] = cum_dist
            cur_w, cur_d = tw, td

    path_d, total_len = _build_orthogonal_path(waypoints)
    is_stationary = total_len <= 1e-6

    est_end_dur = 2.4
    raw_loop = total_len / SNAKE_TARGET_SPEED + est_end_dur
    loop_dur = round(max(SNAKE_MIN_LOOP_SECONDS, min(SNAKE_MAX_LOOP_SECONDS, raw_loop)), 2)

    est_move = max(1.0, loop_dur - est_end_dur)
    est_speed = total_len / est_move if not is_stationary else 0.0
    seg_dt = min(SNAKE_SEGMENT_SPACING / est_speed, 0.08) if est_speed > 0 else 0.0
    dt_tail = SNAKE_SEGMENT_COUNT * seg_dt

    glow_dur = max(0.55, round(dt_tail + 0.12, 2))
    fade_dur = 0.55
    reappear_dur = 0.75
    pause_dur = 0.70
    end_dur = round(glow_dur + fade_dur - 0.15 + reappear_dur + pause_dur, 2)

    if is_stationary:
        move_dur = 0.5
        speed = 0.0
        seg_dt = 0.0
    else:
        move_dur = round(max(1.0, loop_dur - end_dur), 2)
        speed = total_len / move_dur
        seg_dt = min(SNAKE_SEGMENT_SPACING / speed, 0.08)

    cell_hit_times: dict[tuple[int, int], float] = {}
    for pos, dist in hit_distances.items():
        cell_hit_times[pos] = 0.0 if is_stationary else (dist / total_len) * move_dur

    f_move = move_dur / loop_dur
    f_glow_peak = (move_dur + min(0.25, glow_dur * 0.45)) / loop_dur
    f_glow_end = (move_dur + glow_dur) / loop_dur
    f_fade_end = (move_dur + glow_dur + fade_dur) / loop_dur
    f_reappear_start = (move_dur + glow_dur + fade_dur - 0.15) / loop_dur
    f_reappear_end = (move_dur + glow_dur + fade_dur - 0.15 + reappear_dur) / loop_dur

    pulse_values, pulse_key_times = _build_head_pulse_keyframes(
        list(cell_hit_times.values()),
        move_dur,
        glow_dur,
        loop_dur,
    )

    segments: list[dict[str, Any]] = []
    for idx in range(SNAKE_SEGMENT_COUNT, 0, -1):
        t = (idx - 1) / max(1, SNAKE_SEGMENT_COUNT - 1)
        size = round(10.4 - (idx - 1) * 0.6, 2)
        rx = round(2.4 - (idx - 1) * 0.1, 2)
        op = round(0.96 - (idx - 1) * 0.04, 2)
        dt_k = idx * seg_dt
        seg_begin = snake_start + dt_k

        seg_fade_start = max(f_move, (move_dur + glow_dur - dt_k) / loop_dur)
        seg_fade_end = min(0.99, max(seg_fade_start + 0.005, (move_dur + glow_dur + fade_dur - dt_k) / loop_dur))
        segments.append(
            {
                "size": _fmt_num(size, 2),
                "offset": _fmt_num(-size / 2.0, 2),
                "rx": _fmt_num(rx, 2),
                "fill": _lerp_hex_color(SNAKE_BODY_START_COLOR, SNAKE_BODY_END_COLOR, t),
                "opacity_values": f"{_fmt_num(op, 2)};{_fmt_num(op, 2)};0;0",
                "opacity_key_times": f"0;{_fmt_num(seg_fade_start, 4)};{_fmt_num(seg_fade_end, 4)};1",
                "begin": f"{_fmt_num(seg_begin, 2)}s",
            }
        )

    snake = {
        "path_d": path_d,
        "path_len": round(total_len, 1),
        "is_stationary": is_stationary,
        "start_x": _fmt_num(waypoints[0][0], 1),
        "start_y": _fmt_num(waypoints[0][1], 1),
        "dur": f"{_fmt_num(loop_dur, 2)}s",
        "dur_sec": loop_dur,
        "move_dur_sec": move_dur,
        "head_begin": f"{_fmt_num(snake_start, 2)}s",
        "head_color": SNAKE_HEAD_COLOR,
        "eye_color": SNAKE_EYE_COLOR,
        "motion_key_points": "0;1;1",
        "motion_key_times": f"0;{_fmt_num(f_move, 4)};1",
        "head_opacity_values": "1;1;0;0",
        "head_opacity_key_times": f"0;{_fmt_num(f_glow_end, 4)};{_fmt_num(f_fade_end, 4)};1",
        "glow_key_times": f"0;{_fmt_num(f_move, 4)};{_fmt_num(f_glow_peak, 4)};{_fmt_num(f_glow_end, 4)};1",
        "f_reappear_start": f_reappear_start,
        "f_reappear_end": f_reappear_end,
        "pulse_values": pulse_values,
        "pulse_key_times": pulse_key_times,
        "segments": segments,
    }
    return snake, cell_hit_times, counts_by_level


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
    """Render contributions.svg with 52-week rose-scale heatmap and animated snake."""
    weeks = (data.get("calendar_weeks") or [])[-52:]
    all_counts = [
        max(0, int(day.get("count") or 0))
        for week in weeks
        for day in (week.get("days") or [])
    ]
    max_count = max(all_counts) if all_counts else 0

    raw_cells: list[dict[str, Any]] = []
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
            weekday = max(0, min(6, int(day.get("weekday") or 0)))
            count = max(0, int(day.get("count") or 0))
            level = _heatmap_level(count, max_count)
            fill, stroke = HEATMAP_PALETTE[level]
            delay = round(week_idx * 0.022 + weekday * 0.03, 2)
            raw_cells.append(
                {
                    "week_idx": week_idx,
                    "weekday": weekday,
                    "x": 52 + week_idx * 14,
                    "y": 78 + weekday * 14,
                    "color": fill,
                    "stroke": stroke,
                    "level": level,
                    "date": clean_text(day.get("date") or ""),
                    "count": count,
                    "contribution_level": day.get("contributionLevel") or day.get("contribution_level"),
                    "delay": _fmt_num(delay, 2) if delay > 0 else "",
                    "delay_val": delay,
                }
            )

    wave_end = max((c["delay_val"] for c in raw_cells), default=0.0) + 0.4
    snake_start = round(wave_end + 0.2, 2)
    snake, cell_hit_times, _counts_by_level = _build_level_ordered_snake(
        raw_cells,
        snake_start,
    )

    cells: list[dict[str, Any]] = []
    for cell in raw_cells:
        pos = (cell["week_idx"], cell["weekday"])
        has_contrib = cell["count"] > 0 and snake is not None and pos in cell_hit_times
        if has_contrib:
            loop_dur = snake["dur_sec"]
            t_hit = cell_hit_times[pos]
            eat_dur = min(0.22, loop_dur * 0.04)
            f_hit = round(t_hit / loop_dur, 4)
            f_eaten = round((t_hit + eat_dur) / loop_dur, 4)
            f_re_start = round(snake["f_reappear_start"], 4)
            f_re_end = round(snake["f_reappear_end"], 4)
            if f_eaten >= f_re_start:
                f_eaten = round(f_re_start - 0.002, 4)

            cell["has_contrib"] = True
            cell["level_class"] = f"c{cell['level']}"
            if f_hit <= 0.0002:
                cell["key_times"] = (
                    f"0;{_fmt_num(max(0.002, f_eaten), 4)};"
                    f"{_fmt_num(f_re_start, 4)};{_fmt_num(f_re_end, 4)};1"
                )
                cell["opacity_values"] = "1;.04;.04;1;1"
            else:
                if f_eaten <= f_hit:
                    f_eaten = round(f_hit + 0.002, 4)
                cell["key_times"] = (
                    f"0;{_fmt_num(f_hit, 4)};{_fmt_num(f_eaten, 4)};"
                    f"{_fmt_num(f_re_start, 4)};{_fmt_num(f_re_end, 4)};1"
                )
                cell["opacity_values"] = "1;1;.04;.04;1;1"
            cell["eat_begin"] = snake["head_begin"]
        else:
            cell["has_contrib"] = False
        cells.append(cell)

    stats = data.get("stats") or {}
    total_last_year = format_number(int(stats.get("contributions_last_year") or sum(all_counts)))
    template = env.get_template("contributions.svg.j2")
    return template.render(
        alt_text=f"52-Week Contribution Heatmap ({total_last_year} contributions)",
        terminal_host=TERMINAL_HOST,
        total_last_year=total_last_year,
        month_labels=month_labels,
        cells=cells,
        snake=snake,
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
) -> dict[str, str]:
    """Build static profile-linked image blocks for each README marker pair."""
    profile_url = f"https://github.com/{username}"
    raw_base = f"https://raw.githubusercontent.com/{username}/{username}/generated/assets/generated"

    def _image(name: str, alt: str) -> str:
        return (
            f'  <a href="{profile_url}">\n'
            f'    <img src="{raw_base}/{name}.svg" alt="{alt}" width="100%" />\n'
            "  </a>"
        )

    return {
        "HEADER": (
            '<div align="center">\n'
            f"{_image('header', username + ' — Anime Hacker Terminal Banner')}\n"
            "</div>"
        ),
        "STATS": (
            '<div align="center">\n'
            f'{_image("stats", "GitHub Statistics: Contributions, Commits, Pull Requests, and Streaks")}\n'
            "</div>"
        ),
        "CONTRIBUTIONS": (
            '<div align="center">\n'
            f'{_image("contributions", "52-Week Contribution Activity Heatmap")}\n'
            "</div>"
        ),
        "COMMITS": (
            '<div align="center">\n'
            f'{_image("commits", "Latest 12 Commits Across All Repositories")}\n'
            "</div>"
        ),
        "PRS": (
            '<div align="center">\n'
            f'{_image("prs", "Latest 10 Pull Requests History")}\n'
            "</div>"
        ),
        "FOOTER": (
            '<div align="center">\n'
            f'{_image("footer", "System Online — Live Sync Status")}\n'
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
    readme_sections = build_readme_sections(username)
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
