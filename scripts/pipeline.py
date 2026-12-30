import json
import os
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


def main() -> int:
    sheet_id = require_env("GOOGLE_SHEET_ID")
    pixabay_key = require_env("PIXABAY_API_KEY")
    yt_client_id = require_env("YT_CLIENT_ID")
    yt_client_secret = require_env("YT_CLIENT_SECRET")
    yt_refresh_token = require_env("YT_REFRESH_TOKEN")
    fb_page_id = require_env("FB_PAGE_ID")
    fb_page_token = require_env("FB_PAGE_ACCESS_TOKEN")
    ig_user_id = require_env("IG_USER_ID")
    gh_repo = require_env("GITHUB_REPOSITORY")
    gh_token = require_env("GITHUB_TOKEN")
    tts_voice = os.environ.get("TTS_VOICE", "en-US-AndrewMultilingualNeural").strip()
    tts_rate = os.environ.get("TTS_RATE", "-6%").strip()
    publish_live = os.environ.get("PUBLISH_LIVE", "false").lower() == "true"
    max_rows_per_run = int(os.environ.get("MAX_ROWS_PER_RUN", "1"))

    gc = get_sheets_client()
    sh = gc.open_by_key(sheet_id)
    planner = sh.worksheet("Planner")
    analytics = sh.worksheet("Platform_Analytics")

    records = planner.get_all_records()
    headers = planner.row_values(1)
    status_col = headers.index("status") + 1
    published_by_video = load_published_platforms(analytics)

    pending_rows = []
    for idx, row in enumerate(records, start=2):
        status = str(row.get("status", "")).strip().upper()
        vid = str(row.get("video_id", f"ROW-{idx}")).strip()
        if status == "PENDING":
            if status
