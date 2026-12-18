#!/usr/bin/env python3
"""Generate real-time GitHub profile telemetry SVGs (dark & light themes).

Uses GitHub GraphQL (when GITHUB_TOKEN / GH_PAT is provided) with a zero-token
public HTML/REST fallback so it runs both inside GitHub Actions and locally.
Outputs `live-telemetry-dark.svg` and `live-telemetry-light.svg` plus a
`dashboard-state.sha256` fingerprint to avoid redundant deployments.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")
USER_AGENT = "sridhantDalai-dashboard-sync/1.0"

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg_start": "#0d1117",
        "bg_end": "#131826",
        "border": "#263047",
        "card_bg": "#161b2a",
        "card_border": "#27324a",
        "divider": "#232c42",
        "text_primary": "#e6edf3",
        "text_secondary": "#9aa5ce",
        "text_muted": "#6e7a9a",
        "accent_blue": "#7aa2f7",
        "accent_cyan": "#7dcfff",
        "accent_purple": "#bb9af7",
        "accent_green": "#9ece6a",
        "accent_orange": "#ff9e64",
        "grid_line": "#222b40",
        "pill_bg": "#1e2740",
    },
    "light": {
        "bg_start": "#ffffff",
        "bg_end": "#f6f8fc",
        "border": "#d0d7de",
        "card_bg": "#ffffff",
        "card_border": "#dce2ea",
        "divider": "#e5e9f0",
        "text_primary": "#1f2328",
        "text_secondary": "#4c566a",
        "text_muted": "#6e7781",
        "accent_blue": "#2563eb",
        "accent_cyan": "#0284c7",
        "accent_purple": "#7c3aed",
        "accent_green": "#16a34a",
        "accent_orange": "#ea580c",
        "grid_line": "#eaeef4",
        "pill_bg": "#eef2ff",
    },
}

GRAPHQL_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    name
    repositories(privacy: PUBLIC, ownerAffiliations: OWNER) {
      totalCount
    }
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
            contributionLevel
          }
        }
      }
      commitContributionsByRepository(maxRepositories: 6) {
        repository {
          nameWithOwner
          pushedAt
        }
        contributions(first: 1) {
          totalCount
        }
      }
    }
  }
}
"""


def _http_request(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 15,
) -> tuple[int, str]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def _api_get_json(url: str, token: str | None) -> Any:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    _, text = _http_request(url, headers=headers)
    return json.loads(text)


def _fetch_graphql(username: str, token: str) -> dict[str, Any]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    # Include tomorrow UTC so commits logged under IST (+05:30) near midnight are never clipped.
    to_dt = (now_utc + dt.timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0)
    from_dt = (now_utc - dt.timedelta(days=365)).replace(hour=0, minute=0, second=0, microsecond=0)
    payload = json.dumps(
        {
            "query": GRAPHQL_QUERY,
            "variables": {
                "login": username,
                "from": from_dt.isoformat().replace("+00:00", "Z"),
                "to": to_dt.isoformat().replace("+00:00", "Z"),
            },
        }
    ).encode("utf-8")
    _, text = _http_request(
        "https://api.github.com/graphql",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        body=payload,
    )
    parsed = json.loads(text)
    if parsed.get("errors"):
        raise RuntimeError(f"GraphQL error: {parsed['errors'][0]}")
    return parsed["data"]["user"]


def _fetch_contributions_fallback(username: str) -> tuple[int, list[dict[str, Any]]]:
    """Parse GitHub's rolling 53-week contributions calendar fragment."""
    url = f"https://github.com/users/{username}/contributions"
    _, content = _http_request(url)

    total_match = re.search(r"([\d,]+)\s+contributions?\s+in", content)

    tooltip_pattern = re.compile(
        r'<tool-tip[^>]*for="(contribution-day-component-\d+-\d+)"[^>]*>([^<]+)</tool-tip>'
    )
    counts_by_id: dict[str, int] = {}
    for m in tooltip_pattern.finditer(content):
        cid, text = m.group(1), m.group(2)
        num_m = re.search(r"(\d+)\s+contribution", text)
        counts_by_id[cid] = int(num_m.group(1)) if num_m else 0

    level_fallback = {0: 0, 1: 1, 2: 3, 3: 6, 4: 10}
    days_map: dict[str, dict[str, Any]] = {}
    for td_m in re.finditer(r"<td\b[^>]*\bContributionCalendar-day\b[^>]*>", content):
        td = td_m.group(0)
        date_m = re.search(r'\bdata-date="(\d{4}-\d{2}-\d{2})"', td)
        level_m = re.search(r'\bdata-level="(\d)"', td)
        if not date_m or not level_m:
            continue
        date_str = date_m.group(1)
        level = int(level_m.group(1))
        id_m = re.search(r'\bid="(contribution-day-component-\d+-\d+)"', td)
        cid = id_m.group(1) if id_m else ""
        count = counts_by_id.get(cid, level_fallback.get(level, level))
        if level > 0 and count == 0:
            count = level
        days_map[date_str] = {"date": date_str, "count": count, "level": level}

    if not days_map:
        raise RuntimeError(f"No contribution cells found in HTML for {username}")

    days = [days_map[k] for k in sorted(days_map)]
    total = (
        int(total_match.group(1).replace(",", ""))
        if total_match
        else sum(d["count"] for d in days)
    )
    return total, days


def _parse_iso(ts: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _format_ist_short(ts: dt.datetime) -> str:
    local = ts.astimezone(IST)
    return local.strftime("%b %d · %H:%M IST")


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _compute_streaks(days: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (current_streak, longest_streak) over sorted daily records."""
    if not days:
        return 0, 0

    longest = 0
    running = 0
    for d in days:
        if d["count"] > 0:
            running += 1
            longest = max(longest, running)
        else:
            running = 0

    # Walk backwards from the latest active date if it is today/yesterday (IST or UTC).
    by_date = {d["date"]: d["count"] for d in days}
    today_utc = dt.datetime.now(dt.timezone.utc).date()
    today_ist = dt.datetime.now(IST).date()

    anchor = None
    for candidate in sorted({today_ist, today_utc}, reverse=True):
        if by_date.get(candidate.isoformat(), 0) > 0:
            anchor = candidate
            break
    if anchor is None:
        for candidate in sorted({today_ist - dt.timedelta(days=1), today_utc - dt.timedelta(days=1)}, reverse=True):
            if by_date.get(candidate.isoformat(), 0) > 0:
                anchor = candidate
                break

    current = 0
    if anchor is not None:
        cursor = anchor
        while by_date.get(cursor.isoformat(), 0) > 0:
            current += 1
            cursor -= dt.timedelta(days=1)

    return current, longest


def _fetch_recent_activity(username: str, token: str | None) -> tuple[int, list[dict[str, Any]]]:
    """Fetch public repo count and latest activity items across recent repos & events."""
    user_info = _api_get_json(f"https://api.github.com/users/{username}", token)
    public_repos = int(user_info.get("public_repos", 0))

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    # 1. Inspect top recently pushed owned repos (catches brand-new repos faster than /events).
    try:
        repos = _api_get_json(
            f"https://api.github.com/users/{username}/repos?sort=pushed&per_page=8",
            token,
        )
        for repo in repos:
            if repo.get("fork") or repo["name"].lower() == username.lower():
                continue
            pushed_at = repo.get("pushed_at")
            if not pushed_at:
                continue
            repo_name = repo["name"]
            msg = f"Updated {repo.get('language') or 'repository'}"
            commit_ts = _parse_iso(pushed_at)
            try:
                commits = _api_get_json(
                    f"https://api.github.com/repos/{repo['full_name']}/commits?per_page=1",
                    token,
                )
                if commits:
                    msg = commits[0]["commit"]["message"].splitlines()[0]
                    commit_ts = _parse_iso(commits[0]["commit"]["committer"]["date"])
            except (urllib.error.URLError, KeyError, IndexError, ValueError):
                pass

            key = f"{repo_name}:{msg[:24]}"
            if key not in seen_keys:
                seen_keys.add(key)
                items.append(
                    {
                        "repo": repo_name,
                        "summary": msg,
                        "ts": commit_ts,
                        "kind": "commit",
                    }
                )
            if len(items) >= 4:
                break
    except urllib.error.URLError:
        pass

    # 2. Merge public events (catches PRs/issues/commits on external repos too).
    try:
        events = _api_get_json(
            f"https://api.github.com/users/{username}/events/public?per_page=15",
            token,
        )
        for ev in events:
            ev_type = ev.get("type", "")
            repo_full = ev.get("repo", {}).get("name", "")
            repo_short = repo_full.split("/")[-1] if "/" in repo_full else repo_full
            if repo_short.lower() == username.lower():
                continue
            created = _parse_iso(ev["created_at"])
            summary = None
            kind = "event"
            payload = ev.get("payload", {})
            if ev_type == "PushEvent":
                commits = payload.get("commits") or []
                summary = commits[-1]["message"].splitlines()[0] if commits else "Pushed new commits"
                kind = "commit"
            elif ev_type == "PullRequestEvent":
                action = payload.get("action", "updated")
                title = payload.get("pull_request", {}).get("title", "Pull request")
                summary = f"PR {action}: {title}"
                kind = "pr"
            elif ev_type == "CreateEvent":
                ref_type = payload.get("ref_type", "branch")
                summary = f"Created {ref_type}"
                kind = "create"
            elif ev_type == "WatchEvent":
                summary = "Starred repository"
                kind = "star"

            if summary:
                key = f"{repo_short}:{summary[:24]}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    items.append(
                        {
                            "repo": repo_short,
                            "summary": summary,
                            "ts": created,
                            "kind": kind,
                        }
                    )
    except urllib.error.URLError:
        pass

    items.sort(key=lambda item: item["ts"], reverse=True)
    return public_repos, items[:4]


def collect_telemetry(
    username: str, token: str | None, *, gh_pat: str | None = None
) -> dict[str, Any]:
    """Gather contribution calendar, streak KPIs, and recent activity."""
    fb_days: list[dict[str, Any]] = []
    fb_total = 0
    try:
        fb_total, fb_days = _fetch_contributions_fallback(username)
    except Exception:
        fb_days = []

    gql_days: list[dict[str, Any]] = []
    gql_total = 0
    public_repos = 0

    cal_token = gh_pat or (token if not fb_days else None)
    if cal_token:
        try:
            gql_user = _fetch_graphql(username, cal_token)
            public_repos = int(gql_user["repositories"]["totalCount"])
            cal = gql_user["contributionsCollection"]["contributionCalendar"]
            gql_total = int(cal["totalContributions"])
            for week in cal["weeks"]:
                for d in week["contributionDays"]:
                    gql_days.append(
                        {
                            "date": d["date"],
                            "count": int(d["contributionCount"]),
                        }
                    )
            gql_days.sort(key=lambda d: d["date"])
        except Exception:
            gql_days = []

    if gql_days and fb_days:
        gql_map = {d["date"]: d["count"] for d in gql_days}
        fb_map = {d["date"]: d["count"] for d in fb_days}
        common = set(gql_map) & set(fb_map)
        gql_common = sum(gql_map[k] for k in common)
        fb_common = sum(fb_map[k] for k in common)
        if gql_common >= fb_common:
            total_365, days = gql_total, gql_days
        else:
            total_365, days = fb_total, fb_days
    elif fb_days:
        total_365, days = fb_total, fb_days
    else:
        total_365, days = gql_total, gql_days

    if not days:
        raise RuntimeError(f"Unable to fetch contribution calendar for {username}")

    fetched_repos, recent_items = _fetch_recent_activity(username, gh_pat or token)
    if public_repos == 0:
        public_repos = fetched_repos

    # Trim future empty padding day if today UTC hasn't started yet in UTC.
    today_ist_str = dt.datetime.now(IST).date().isoformat()
    while days and days[-1]["date"] > today_ist_str and days[-1]["count"] == 0:
        days.pop()

    current_streak, longest_streak = _compute_streaks(days)
    last_30_days = days[-30:] if len(days) >= 30 else days
    last_7_days = days[-7:] if len(days) >= 7 else days

    last_30_total = sum(d["count"] for d in last_30_days)
    last_7_total = sum(d["count"] for d in last_7_days)
    today_count = days[-1]["count"] if days else 0
    active_days = sum(1 for d in days if d["count"] > 0)

    peak_day = max(last_30_days, key=lambda d: d["count"], default={"date": today_ist_str, "count": 0})

    return {
        "username": username,
        "synced_ist": dt.datetime.now(IST).strftime("%d %b %Y · %H:%M IST"),
        "total_365": total_365,
        "active_days": active_days,
        "current_streak": current_streak,
        "longest_streak": longest_streak,
        "last_30_total": last_30_total,
        "last_7_total": last_7_total,
        "today_count": today_count,
        "public_repos": public_repos,
        "latest_repo": recent_items[0]["repo"] if recent_items else "sridhantDalai",
        "spark_days": last_30_days,
        "peak_30": peak_day,
        "recent_items": recent_items,
    }


def _smooth_sparkline_paths(
    points: list[tuple[float, float]], baseline_y: float
) -> tuple[str, str]:
    """Build smooth cubic-bezier line and closed area SVG paths."""
    if not points:
        return "", ""
    if len(points) == 1:
        x, y = points[0]
        return f"M {x:.1f} {y:.1f}", f"M {x:.1f} {baseline_y:.1f} L {x:.1f} {y:.1f} L {x:.1f} {baseline_y:.1f} Z"

    line_parts = [f"M {points[0][0]:.1f} {points[0][1]:.1f}"]
    for i in range(1, len(points)):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        cx = (x0 + x1) / 2.0
        line_parts.append(f"C {cx:.1f} {y0:.1f}, {cx:.1f} {y1:.1f}, {x1:.1f} {y1:.1f}")

    line_path = " ".join(line_parts)
    area_path = (
        f"{line_path} L {points[-1][0]:.1f} {baseline_y:.1f} "
        f"L {points[0][0]:.1f} {baseline_y:.1f} Z"
    )
    return line_path, area_path


def render_telemetry_svg(data: dict[str, Any], theme_name: str) -> str:
    """Render an 880x340 real-time telemetry SVG card for the given theme."""
    t = THEMES[theme_name]
    w, h = 880, 340

    # Sparkline geometry inside left panel (x=24..440, y=142..322)
    spark_days = data["spark_days"] or [{"date": "", "count": 0}]
    chart_x0, chart_x1 = 42.0, 422.0
    chart_y_top, chart_y_bot = 192.0, 286.0
    max_val = max((d["count"] for d in spark_days), default=1)
    max_val = max(max_val, 1)

    n = len(spark_days)
    points: list[tuple[float, float]] = []
    for idx, day in enumerate(spark_days):
        px = chart_x0 + (idx / max(n - 1, 1)) * (chart_x1 - chart_x0)
        ratio = day["count"] / max_val
        py = chart_y_bot - ratio * (chart_y_bot - chart_y_top)
        points.append((px, py))

    line_path, area_path = _smooth_sparkline_paths(points, chart_y_bot)

    peak_idx = max(range(n), key=lambda i: spark_days[i]["count"])
    peak_px, peak_py = points[peak_idx]
    peak_date_label = spark_days[peak_idx]["date"][5:] if spark_days[peak_idx]["date"] else "Today"

    # Build KPI card markup uniformly
    kpis = [
        (
            "365D CONTRIBUTIONS",
            str(data["total_365"]),
            f"{data['active_days']} active days",
            t["accent_blue"],
        ),
        (
            "CURRENT STREAK",
            f"{data['current_streak']}d",
            f"Best: {data['longest_streak']}d streak",
            t["accent_orange"],
        ),
        (
            "LAST 30 DAYS",
            str(data["last_30_total"]),
            f"Today: {data['today_count']} · 7D: {data['last_7_total']}",
            t["accent_green"],
        ),
        (
            "PUBLIC REPOS",
            str(data["public_repos"]),
            _truncate(f"Active: {data['latest_repo']}", 24),
            t["accent_purple"],
        ),
    ]

    kpi_svg = []
    for idx, (label, val, sub, color) in enumerate(kpis):
        kx = 24 + idx * 211
        kpi_svg.append(
            f'<rect x="{kx}" y="62" width="199" height="66" rx="10" fill="{t["card_bg"]}" stroke="{t["card_border"]}"/>'
            f'<rect x="{kx}" y="62" width="4" height="66" rx="2" fill="{color}"/>'
            f'<text x="{kx + 16}" y="81" class="kpi-label" fill="{t["text_muted"]}">{html.escape(label)}</text>'
            f'<text x="{kx + 16}" y="106" class="kpi-val" fill="{t["text_primary"]}">{html.escape(val)}</text>'
            f'<text x="{kx + 16}" y="121" class="kpi-sub" fill="{t["text_secondary"]}">{html.escape(sub)}</text>'
        )

    # Sparkline dots for non-zero days
    dots_svg = []
    for idx, (px, py) in enumerate(points):
        cnt = spark_days[idx]["count"]
        if cnt > 0:
            is_peak = idx == peak_idx
            is_last = idx == n - 1
            r = "4" if (is_peak or is_last) else "2.4"
            dot_color = t["accent_cyan"] if is_last else (t["accent_purple"] if is_peak else t["accent_blue"])
            dots_svg.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r}" fill="{dot_color}" stroke="{t["card_bg"]}" stroke-width="1.2"/>'
            )

    # Recent activity rows inside right panel (x=454..856, y=142..322)
    kind_colors = {
        "commit": t["accent_green"],
        "pr": t["accent_purple"],
        "create": t["accent_cyan"],
        "star": t["accent_orange"],
        "event": t["accent_blue"],
    }
    activity_svg = []
    recent_items = data["recent_items"]
    if not recent_items:
        activity_svg.append(
            f'<text x="474" y="218" class="row-sub" fill="{t["text_muted"]}">No recent public events recorded.</text>'
        )
    else:
        for idx, item in enumerate(recent_items[:4]):
            ry = 188 + idx * 33
            dot_c = kind_colors.get(item["kind"], t["accent_blue"])
            repo_text = _truncate(item["repo"], 24)
            msg_text = _truncate(item["summary"], 34)
            ts_text = _format_ist_short(item["ts"])
            if idx > 0:
                activity_svg.append(
                    f'<line x1="472" y1="{ry - 13}" x2="838" y2="{ry - 13}" stroke="{t["grid_line"]}" stroke-width="1"/>'
                )
            activity_svg.append(
                f'<circle cx="477" cy="{ry - 4}" r="3.5" fill="{dot_c}"/>'
                f'<text x="490" y="{ry}" class="row-repo" fill="{t["accent_blue"]}">{html.escape(repo_text)}</text>'
                f'<text x="490" y="{ry + 13}" class="row-sub" fill="{t["text_secondary"]}">{html.escape(msg_text)}</text>'
                f'<text x="838" y="{ry + 3}" text-anchor="end" class="row-ts" fill="{t["text_muted"]}">{html.escape(ts_text)}</text>'
            )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="Real-time GitHub telemetry for {html.escape(data['username'])}">
  <defs>
    <linearGradient id="bg-{theme_name}" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{t['bg_start']}"/>
      <stop offset="100%" stop-color="{t['bg_end']}"/>
    </linearGradient>
    <linearGradient id="wave-line-{theme_name}" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="{t['accent_blue']}"/>
      <stop offset="55%" stop-color="{t['accent_purple']}"/>
      <stop offset="100%" stop-color="{t['accent_cyan']}"/>
    </linearGradient>
    <linearGradient id="wave-area-{theme_name}" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="{t['accent_blue']}" stop-opacity="0.34"/>
      <stop offset="100%" stop-color="{t['accent_blue']}" stop-opacity="0.02"/>
    </linearGradient>
  </defs>
  <style>
    .hdr-title {{ font: 700 12px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; letter-spacing: 0.9px; }}
    .hdr-pill {{ font: 600 10px 'SFMono-Regular', Consolas, monospace; }}
    .hdr-sync {{ font: 500 10.5px 'SFMono-Regular', Consolas, monospace; }}
    .kpi-label {{ font: 700 9.5px 'SFMono-Regular', Consolas, monospace; letter-spacing: 0.7px; }}
    .kpi-val {{ font: 700 22px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; }}
    .kpi-sub {{ font: 500 10.5px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; }}
    .panel-title {{ font: 700 10.5px 'SFMono-Regular', Consolas, monospace; letter-spacing: 0.7px; }}
    .axis {{ font: 500 9.5px 'SFMono-Regular', Consolas, monospace; }}
    .row-repo {{ font: 700 11px 'SFMono-Regular', Consolas, monospace; }}
    .row-sub {{ font: 500 10px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; }}
    .row-ts {{ font: 500 9.5px 'SFMono-Regular', Consolas, monospace; }}
    @keyframes pulseRing {{
      0% {{ r: 4.5; opacity: 0.85; }}
      75% {{ r: 10; opacity: 0; }}
      100% {{ r: 10; opacity: 0; }}
    }}
    .ping {{ animation: pulseRing 2.2s cubic-bezier(0.2, 0.8, 0.4, 1) infinite; }}
  </style>

  <rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="14" fill="url(#bg-{theme_name})" stroke="{t['border']}"/>

  <!-- Header -->
  <circle cx="30" cy="25" r="4.5" fill="{t['accent_green']}"/>
  <circle cx="30" cy="25" r="4.5" fill="{t['accent_green']}" class="ping"/>
  <text x="44" y="29" class="hdr-title" fill="{t['text_primary']}">LIVE MISSION TELEMETRY</text>
  <rect x="220" y="15" width="166" height="20" rx="10" fill="{t['pill_bg']}" stroke="{t['card_border']}"/>
  <text x="303" y="28.5" text-anchor="middle" class="hdr-pill" fill="{t['accent_cyan']}">NIT PATNA · ML LEAD</text>
  <text x="856" y="29" text-anchor="end" class="hdr-sync" fill="{t['text_muted']}">SYNCED · {html.escape(data['synced_ist'])}</text>
  <line x1="24" y1="48" x2="856" y2="48" stroke="{t['divider']}" stroke-width="1"/>

  <!-- KPI Cards -->
  {''.join(kpi_svg)}

  <!-- Left Panel: 30-Day Contribution Pulse -->
  <rect x="24" y="142" width="416" height="180" rx="10" fill="{t['card_bg']}" stroke="{t['card_border']}"/>
  <text x="42" y="164" class="panel-title" fill="{t['text_secondary']}">30-DAY CONTRIBUTION PULSE</text>
  <rect x="314" y="151" width="110" height="18" rx="9" fill="{t['pill_bg']}"/>
  <text x="369" y="163.5" text-anchor="middle" class="axis" fill="{t['accent_purple']}">Peak: {data['peak_30']['count']} ({html.escape(peak_date_label)})</text>

  <line x1="42" y1="{chart_y_top:.0f}" x2="422" y2="{chart_y_top:.0f}" stroke="{t['grid_line']}" stroke-dasharray="3,3"/>
  <line x1="42" y1="{(chart_y_top + chart_y_bot) / 2:.0f}" x2="422" y2="{(chart_y_top + chart_y_bot) / 2:.0f}" stroke="{t['grid_line']}" stroke-dasharray="3,3"/>
  <line x1="42" y1="{chart_y_bot:.0f}" x2="422" y2="{chart_y_bot:.0f}" stroke="{t['grid_line']}"/>

  <path d="{area_path}" fill="url(#wave-area-{theme_name})"/>
  <path d="{line_path}" fill="none" stroke="url(#wave-line-{theme_name})" stroke-width="2.5" stroke-linecap="round"/>
  {''.join(dots_svg)}

  <text x="42" y="307" class="axis" fill="{t['text_muted']}">30d ago</text>
  <text x="232" y="307" text-anchor="middle" class="axis" fill="{t['text_muted']}">15d ago</text>
  <text x="422" y="307" text-anchor="end" class="axis" fill="{t['accent_cyan']}">Today ({data['today_count']})</text>

  <!-- Right Panel: Real-Time Activity Stream -->
  <rect x="454" y="142" width="402" height="180" rx="10" fill="{t['card_bg']}" stroke="{t['card_border']}"/>
  <text x="472" y="164" class="panel-title" fill="{t['text_secondary']}">REAL-TIME ACTIVITY STREAM</text>
  <rect x="762" y="151" width="76" height="18" rx="9" fill="{t['pill_bg']}"/>
  <text x="800" y="163.5" text-anchor="middle" class="axis" fill="{t['accent_green']}">AUTO-SYNC</text>

  {''.join(activity_svg)}
</svg>
"""
    return svg


def compute_state_fingerprint(data: dict[str, Any]) -> str:
    """Hash everything except wall-clock sync time to detect real profile changes."""
    stable_payload = {
        "total_365": data["total_365"],
        "current_streak": data["current_streak"],
        "longest_streak": data["longest_streak"],
        "public_repos": data["public_repos"],
        "spark_days": data["spark_days"],
        "recent_items": [
            {"repo": i["repo"], "summary": i["summary"], "ts": i["ts"].isoformat()}
            for i in data["recent_items"]
        ],
    }
    raw = json.dumps(stable_payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate live GitHub dashboard SVGs.")
    parser.add_argument("--username", default=os.getenv("GITHUB_USERNAME", "sridhantDalai"))
    parser.add_argument("--out-dir", default="dist")
    args = parser.parse_args()

    gh_pat = os.getenv("GH_PAT") or None
    token = gh_pat or os.getenv("GITHUB_TOKEN") or None
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    data = collect_telemetry(args.username, token, gh_pat=gh_pat)
    for theme in ("dark", "light"):
        svg_text = render_telemetry_svg(data, theme)
        (out_dir / f"live-telemetry-{theme}.svg").write_text(svg_text, encoding="utf-8")

    fingerprint = compute_state_fingerprint(data)
    (out_dir / "dashboard-state.sha256").write_text(fingerprint + "\n", encoding="utf-8")
    print(
        f"Generated live telemetry SVGs for {args.username}: "
        f"365d={data['total_365']}, streak={data['current_streak']}d, "
        f"30d={data['last_30_total']}, repos={data['public_repos']}, sha={fingerprint[:12]}"
    )


if __name__ == "__main__":
    main()
