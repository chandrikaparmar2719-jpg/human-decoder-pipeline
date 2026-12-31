import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import gspread
import requests
from google.oauth2.service_account import Credentials

from media_builder import (
    download_clips,
    generate_thumbnail,
    mix_ambient_bed,
    render_long_video,
    render_vertical_reel,
    synthesize_voiceover,
    upload_video_to_github_release,
)
from publishers import (
    upload_to_facebook_reel,
    upload_to_instagram_reel,
    upload_to_youtube,
    upload_youtube_thumbnail,
)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def get_sheets_client() -> gspread.Client:
    raw_json = require_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    info = json.loads(raw_json)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds)


def search_pixabay_videos(api_key: str, query: str, limit: int = 3) -> list[str]:
    clean_query = (query.split(",")[0] if query else "psychology").strip()
    resp = requests.get(
        "https://pixabay.com/api/videos/",
        params={"key": api_key, "q": clean_query, "per_page": max(limit, 3)},
        timeout=30,
    )
    resp.raise_for_status()
    hits = resp.json().get("hits", [])
    urls = []
    for h in hits:
        videos = h.get("videos", {})
        for quality in ("large", "medium", "small"):
            if quality in videos and videos[quality].get("url"):
                urls.append(videos[quality]["url"])
                break
    return urls[:limit]


def refresh_youtube_access_token(
    client_id: str, client_secret: str, refresh_token: str
) -> str:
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


def verify_meta_targets(page_id: str, page_token: str, ig_user_id: str) -> dict:
    fb_resp = requests.get(
        f"https://graph.facebook.com/v21.0/{page_id}",
        params={"fields": "id,name", "access_token": page_token},
        timeout=30,
    )
    fb_resp.raise_for_status()

    ig_resp = requests.get(
        f"https://graph.facebook.com/v21.0/{ig_user_id}",
        params={"fields": "id,username", "access_token": page_token},
        timeout=30,
    )
    ig_resp.raise_for_status()
    return {"fb": fb_resp.json(), "ig": ig_resp.json()}


def load_published_platforms(analytics_ws) -> dict[str, set[str]]:
    published: dict[str, set[str]] = {}
    for rec in analytics_ws.get_all_records():
        vid = str(rec.get("video_id", "")).strip()
        platform = str(rec.get("platform", "")).strip().lower()
        if not vid or not platform:
            continue
        if platform.startswith("media_release_"):
            continue
        published.setdefault(vid, set()).add(platform)
    return published


def _find_improvement_worksheet(sh: gspread.Spreadsheet, preferred_name: str):
    target_norm = " ".join(preferred_name.strip().lower().split())
    for ws in sh.worksheets():
        ws_norm = " ".join(ws.title.strip().lower().split())
        if ws_norm == target_norm:
            return ws
    for ws in sh.worksheets():
        ws_norm = " ".join(ws.title.strip().lower().split())
        if "improvement" in ws_norm or "next plan" in ws_norm:
            return ws
    return None


def _pick_field(rec: dict, candidates: tuple[str, ...]) -> str:
    lowered = {str(k).strip().lower(): v for k, v in rec.items()}
    for cand in candidates:
        val = lowered.get(cand.lower())
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _parse_topics(raw_topics: str) -> list[str]:
    parts = re.split(r"[,;\n]+", raw_topics or "")
    cleaned: list[str] = []
    seen: set[str] = set()
    for p in parts:
        t = re.sub(r"\s+", " ", p).strip(" -•\t")
        if not t:
            continue
        key = t.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(t)
    return cleaned


def _slug_id(topic: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", topic.upper())
    code = "-".join(words[:3]) if words else "TOPIC"
    return f"IMP-{code[:24]}"


def log_improvement_plan(
    sh: gspread.Spreadsheet,
    sheet_name: str = "Improvement and Next Plan",
    max_items: int = 10,
) -> None:
    try:
        ws = _find_improvement_worksheet(sh, sheet_name)
        if ws is None:
            print(f"[improvement-plan] tab '{sheet_name}' not found; skipping audit")
            return

        rows = ws.get_all_records()
        non_empty = []
        for idx, rec in enumerate(rows, start=2):
            week_of = _pick_field(rec, ("week_of",))
            hook = _pick_field(rec, ("top_performing_hook",))
            pattern = _pick_field(rec, ("retention_or_engagement_pattern",))
            change = _pick_field(rec, ("what_to_change",))
            topics = _pick_field(rec, ("next_batch_topics",))
            if any((week_of, hook, pattern, change, topics)):
                non_empty.append((idx, week_of, hook, pattern, change, topics))

        if not non_empty:
            print(
                f"[improvement-plan] tab='{ws.title}' has 0 filled rows (columns: week_of, top_performing_hook, retention_or_engagement_pattern, what_to_change, next_batch_topics)"
            )
            return

        print(f"[improvement-plan] tab='{ws.title}' filled_rows={len(non_empty)}")
        for row_idx, week_of, hook, pattern, change, topics in non_empty[
            -max(max_items, 1) :
        ]:
            print(
                f"[improvement-plan] row={row_idx} | week={week_of or '-'} | hook={hook or '-'} | change={change or '-'} | next_topics={topics or '-'}"
            )
    except Exception as exc:
        print(f"[improvement-plan] audit warning ({exc})", file=sys.stderr)


def promote_ready_improvements(
    sh: gspread.Spreadsheet,
    planner_ws,
    sheet_name: str = "Improvement and Next Plan",
    max_promote: int = 5,
) -> int:
    try:
        ws = _find_improvement_worksheet(sh, sheet_name)
        if ws is None:
            print(f"[improvement-promote] tab '{sheet_name}' not found; skipping")
            return 0

        rows = ws.get_all_records()
        latest_row = None
        for idx, rec in enumerate(rows, start=2):
            topics_raw = _pick_field(rec, ("next_batch_topics",))
            change = _pick_field(rec, ("what_to_change",))
            hook = _pick_field(rec, ("top_performing_hook",))
            if topics_raw:
                latest_row = (idx, hook, change, topics_raw)

        if not latest_row:
            print("[improvement-promote] no next_batch_topics found; skipping")
            return 0

        row_idx, hook, change, topics_raw = latest_row
        topics = _parse_topics(topics_raw)

        planner_headers = planner_ws.row_values(1)
        existing_rows = planner_ws.get_all_records()
        existing_ids = {
            str(r.get("video_id", "")).strip().lower()
            for r in existing_rows
            if str(r.get("video_id", "")).strip()
        }
        existing_hooks = {
            str(r.get("hook_title", "")).strip().lower()
            for r in existing_rows
            if str(r.get("hook_title", "")).strip()
        }

        promoted = 0
        for topic in topics:
            if promoted >= max(max_promote, 1):
                break
            if topic.lower() in existing_hooks:
                continue

            video_id = _slug_id(topic)
            suffix = 2
            while video_id.lower() in existing_ids:
                video_id = f"{_slug_id(topic)}-{suffix}"
                suffix += 1

            script_body = (
                f"{topic}. "
                + (f"Focus: {change}. " if change else "")
                + (f"Inspired by hook: {hook}." if hook else "")
            ).strip()

            field_map = {
                "video_id": video_id,
                "format": "short",
                "status": "PENDING",
                "pixabay_keywords": "psychology,mindset",
                "hook_title": topic,
                "script_body": script_body,
                "thumb_text": topic,
                "yt_title": topic,
                "yt_description": script_body,
                "yt_tags": "psychology,humanbehavior,mindset",
                "ig_fb_caption": f"{topic}\n\n{script_body}",
            }

            new_row = [field_map.get(str(h).strip().lower(), "") for h in planner_headers]
            planner_ws.append_row(new_row, value_input_option="USER_ENTERED")
            existing_ids.add(video_id.lower())
            existing_hooks.add(topic.lower())
            promoted += 1
            print(
                f"[improvement-promote] from row={row_idx} added {video_id} ('{topic}') as PENDING"
            )

        print(f"[improvement-promote] total promoted={promoted}")
        return promoted
    except Exception as exc:
        print(f"[improvement-promote] warning ({exc})", file=sys.stderr)
        return 0


def main() -> int:
