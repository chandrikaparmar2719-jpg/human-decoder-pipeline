import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import gspread
import requests
from google.oauth2.service_account import Credentials

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def get_sheets_client() -> gspread.Client:
    raw_json = require_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    creds = Credentials.from_service_account_info(json.loads(raw_json), scopes=SCOPES)
    return gspread.authorize(creds)


def refresh_youtube_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("YouTube token refresh did not return access_token")
    return token


def extract_yt_video_id(notes: str) -> str:
    if not notes:
        return ""
    match = re.search(r"(?:youtu\.be/|v=|shorts/)([A-Za-z0-9_-]{11})", notes)
    return match.group(1) if match else ""


def fetch_youtube_stats(video_ids: list[str], access_token: str) -> dict[str, dict]:
    stats: dict[str, dict] = {}
    headers = {"Authorization": f"Bearer {access_token}"}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics,snippet", "id": ",".join(chunk)},
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        for item in resp.json().get("items", []):
            s = item.get("statistics", {})
            stats[item["id"]] = {
                "views": int(s.get("viewCount", 0) or 0),
                "likes": int(s.get("likeCount", 0) or 0),
                "comments": int(s.get("commentCount", 0) or 0),
                "title": (item.get("snippet") or {}).get("title", ""),
            }
    return stats


def _find_improvement_ws(sh: gspread.Spreadsheet, name: str):
    target = " ".join(name.strip().lower().split())
    for ws in sh.worksheets():
        norm = " ".join(ws.title.strip().lower().split())
        if norm == target or "improvement" in norm or "next plan" in norm:
            return ws
    return None


def main() -> int:
    sheet_id = require_env("GOOGLE_SHEET_ID")
    yt_client_id = require_env("YT_CLIENT_ID")
    yt_client_secret = require_env("YT_CLIENT_SECRET")
    yt_refresh_token = require_env("YT_REFRESH_TOKEN")

    review_sheet_name = os.environ.get(
        "IMPROVEMENT_SHEET_NAME", "Improvements_&_Next_Plan"
    ).strip()
    lookback_days = int(os.environ.get("REVIEW_LOOKBACK_DAYS", "7"))
    seed_topics = os.environ.get(
        "DEFAULT_NEXT_TOPICS",
        "confirmation bias, spotlight effect, anchoring bias",
    ).strip()

    gc = get_sheets_client()
    sh = gc.open_by_key(sheet_id)
    planner_ws = sh.worksheet("Planner")
    analytics_ws = sh.worksheet("Platform_Analytics")
    review_ws = _find_improvement_ws(sh, review_sheet_name)
    if review_ws is None:
        raise RuntimeError(
            f"Could not find improvement worksheet matching '{review_sheet_name}'"
        )

    planner_hooks = {
        str(r.get("video_id", "")).strip(): str(
            r.get("hook_title") or r.get("yt_title") or ""
        ).strip()
        for r in planner_ws.get_all_records()
        if str(r.get("video_id", "")).strip()
    }

    analytics_rows = analytics_ws.get_all_records()
    headers = [str(h).strip().lower() for h in analytics_ws.row_values(1)]

    yt_targets: list[tuple[int, str, str]] = []
    for row_idx, rec in enumerate(analytics_rows, start=2):
        platform = str(rec.get("platform", "")).strip().lower()
        if not platform.startswith("youtube"):
            continue
        notes = str(rec.get("notes", "") or rec.get("url", "") or "")
        yt_id = extract_yt_video_id(notes)
        if yt_id:
            yt_targets.append((row_idx, str(rec.get("video_id", "")).strip(), yt_id))

    yt_stats: dict[str, dict] = {}
    if yt_targets:
        try:
            token = refresh_youtube_token(
                yt_client_id, yt_client_secret, yt_refresh_token
            )
            yt_stats = fetch_youtube_stats(
                sorted({yt_id for _, _, yt_id in yt_targets}), token
            )
        except Exception as exc:
            print(
                f"[analytics-review] YouTube stats fetch warning: {exc}",
                file=sys.stderr,
            )

    col_views = headers.index("views") + 1 if "views" in headers else None
    col_likes = headers.index("likes") + 1 if "likes" in headers else None
    col_comments = headers.index("comments") + 1 if "comments" in headers else None

    ranked: list[tuple[int, str, str]] = []
    for row_idx, vid, yt_id in yt_targets:
        info = yt_stats.get(yt_id)
        if not info:
            continue
        if col_views:
            analytics_ws.update_cell(row_idx, col_views, info["views"])
        if col_likes:
            analytics_ws.update_cell(row_idx, col_likes, info["likes"])
        if col_comments:
            analytics_ws.update_cell(row_idx, col_comments, info["comments"])
        label = planner_hooks.get(vid) or info["title"] or vid
        ranked.append((info["views"], vid, label))

    ranked.sort(reverse=True)
    now_utc = datetime.now(timezone.utc)
    week_of = (now_utc - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    existing_weeks = {
        str(r.get("week_of", "")).strip() for r in review_ws.get_all_records()
    }
    if week_of in existing_weeks:
        print(
            f"[analytics-review] review for week_of={week_of} already exists; skipping append"
        )
        return 0

    if ranked:
        top_views, top_vid, top_hook = ranked[0]
        top_summary = f"{top_vid}: {top_hook} ({top_views} views)"
        pattern = (
            f"Sampled {len(ranked)} YouTube uploads; total views={sum(v for v, _, _ in ranked)}"
        )
        what_to_change = (
            "Double down on the top hook framing in the first 3s; keep ambient bed audible under narration"
        )
    else:
        top_summary = "No YouTube view stats yet (initial run)"
        pattern = "Awaiting 7-day retention/CTR baseline"
        what_to_change = "Verify publish_live runs and keep ambient bed audible under narration"

    review_ws.append_row(
        [week_of, top_summary, pattern, what_to_change, seed_topics],
        value_input_option="USER_ENTERED",
    )
    print(f"[analytics-review] appended review for week_of={week_of} -> {top_summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
