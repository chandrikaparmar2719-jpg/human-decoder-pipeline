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
    tts_voice = os.environ.get("TTS_VOICE", "en-US-BrianMultilingualNeural").strip()
    tts_rate = os.environ.get("TTS_RATE", "-8%").strip()
    tts_pitch = os.environ.get("TTS_PITCH", "-2Hz").strip()
    ambient_music_path = os.environ.get("AMBIENT_MUSIC_PATH", "").strip()
    ambient_music_volume = float(os.environ.get("AMBIENT_MUSIC_VOLUME", "0.65"))
    ambient_music_mode = os.environ.get("AMBIENT_MUSIC_MODE", "procedural").strip()
    improvement_sheet_name = os.environ.get(
        "IMPROVEMENT_SHEET_NAME", "Improvement and Next Plan"
    ).strip()
    improvement_log_limit = int(os.environ.get("IMPROVEMENT_LOG_LIMIT", "10"))
    promote_improvements = (
        os.environ.get("PROMOTE_IMPROVEMENTS", "false").strip().lower() == "true"
    )
    max_promote_per_run = int(os.environ.get("MAX_PROMOTE_PER_RUN", "5"))
    publish_live = os.environ.get("PUBLISH_LIVE", "false").lower() == "true"
    max_rows_per_run = int(os.environ.get("MAX_ROWS_PER_RUN", "1"))

    gc = get_sheets_client()
    sh = gc.open_by_key(sheet_id)
    log_improvement_plan(
        sh,
        sheet_name=improvement_sheet_name,
        max_items=improvement_log_limit,
    )

    planner = sh.worksheet("Planner")
    analytics = sh.worksheet("Platform_Analytics")

    if promote_improvements:
        promote_ready_improvements(
            sh,
            planner,
            sheet_name=improvement_sheet_name,
            max_promote=max_promote_per_run,
        )

    records = planner.get_all_records()
    headers = planner.row_values(1)
    status_col = headers.index("status") + 1
    published_by_video = load_published_platforms(analytics)

    pending_rows = []
    for idx, row in enumerate(records, start=2):
        status = str(row.get("status", "")).strip().upper()
        vid = str(row.get("video_id", f"ROW-{idx}")).strip()
        if status == "PENDING":
            if len(published_by_video.get(vid, set())) >= (
                3 if str(row.get("format", "short")).strip().lower() != "long" else 1
            ):
                planner.update_cell(idx, status_col, "PUBLISHED")
                print(
                    f"{vid}: already has all platform rows in Platform_Analytics; marking PUBLISHED"
                )
                continue
            pending_rows.append((idx, row))

    if not pending_rows:
        print("No PENDING rows found in Planner.")
        return 0

    selected_rows = pending_rows[:max_rows_per_run]
    print(
        f"Found {len(pending_rows)} PENDING row(s); processing {len(selected_rows)} in this run."
    )

    yt_access_token = refresh_youtube_access_token(
        yt_client_id, yt_client_secret, yt_refresh_token
    )
    meta_info = verify_meta_targets(fb_page_id, fb_page_token, ig_user_id)
    print(
        "Verified YouTube OAuth refresh and Meta targets:",
        meta_info["ig"].get("username"),
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for row_num, row in selected_rows:
        video_id = str(row.get("video_id", f"ROW-{row_num}")).strip()
        media_format = str(row.get("format", "short")).strip().lower()
        if media_format not in ("short", "long"):
            media_format = "short"

        keywords = str(row.get("pixabay_keywords", "psychology")).strip()
        script_text = str(
            row.get("script_body") or row.get("hook_title") or ""
        ).strip()
        hook_title = str(row.get("hook_title") or video_id).strip()
        thumb_text = str(row.get("thumb_text") or hook_title).strip()
        yt_title = str(row.get("yt_title") or hook_title).strip()
        yt_description = str(row.get("yt_description") or script_text).strip()
        yt_tags = str(row.get("yt_tags") or "psychology,humanbehavior").strip()
        ig_fb_caption = str(
            row.get("ig_fb_caption") or f"{hook_title}\n\n{script_text}".strip()
        ).strip()
        clip_limit = 6 if media_format == "long" else 3
        cue_max_words = 8 if media_format == "long" else 4
        cue_wrap_width = 52 if media_format == "long" else 24

        try:
            clips = search_pixabay_videos(pixabay_key, keywords, limit=clip_limit)
            print(f"{video_id} ({media_format}): found {len(clips)} Pixabay clip(s)")

            with TemporaryDirectory() as tmp:
                work_dir = Path(tmp)
                audio_path = work_dir / "voiceover.mp3"
                cues_path = work_dir / "cues.json"
                out_mp4 = work_dir / f"{video_id}.mp4"
                thumb_path = work_dir / f"{video_id}_thumb.jpg"

                duration = synthesize_voiceover(
                    script_text,
                    audio_path,
                    tts_voice,
                    cues_out=cues_path,
                    max_words=cue_max_words,
                    wrap_width=cue_wrap_width,
                    rate=tts_rate,
                    pitch=tts_pitch,
                )
                mixed_audio_path = mix_ambient_bed(
                    voice_mp3=audio_path,
                    out_mp3=work_dir / "voiceover_mixed.mp3",
                    work_dir=work_dir,
                    music_path=ambient_music_path,
                    volume=ambient_music_volume,
                    mode=ambient_music_mode,
                )
                cue_count = (
                    len(json.loads(cues_path.read_text(encoding="utf-8")))
                    if cues_path.exists()
                    else 0
                )
                print(f"{video_id}: duration={duration:.1f}s, cue_count={cue_count}")
                downloaded = download_clips(clips, work_dir, limit=clip_limit)

                if media_format == "long":
                    render_long_video(
                        downloaded,
                        mixed_audio_path,
                        hook_title,
                        out_mp4,
                        work_dir,
                        script_body=script_text,
                        cues_path=cues_path,
                    )
                else:
                    render_vertical_reel(
                        downloaded,
                        mixed_audio_path,
                        hook_title,
                        out_mp4,
                        work_dir,
                        script_body=script_text,
                        cues_path=cues_path,
                    )

                generate_thumbnail(out_mp4, thumb_text, thumb_path, work_dir)

                media_url = upload_video_to_github_release(
                    out_mp4, video_id, gh_repo, gh_token
                )
                print(
                    f"{video_id}: hosted {media_format} URL -> {media_url} ({duration:.1f}s)"
                )

                thumb_url = ""
                if thumb_path.exists():
                    thumb_url = upload_video_to_github_release(
                        thumb_path,
                        video_id,
                        gh_repo,
                        gh_token,
                        content_type="image/jpeg",
                        asset_name=f"{video_id}_thumb.jpg",
                    )
                    print(f"{video_id}: hosted thumbnail URL -> {thumb_url}")

                if not publish_live:
                    planner.update_cell(row_num, status_col, "RENDERED_DRY_RUN")
                    analytics.append_row([
                        now_iso,
                        video_id,
                        f"media_release_{media_format}",
                        0,
                        0,
                        0,
                        0,
                        f"format={media_format}; duration={duration:.1f}s; url={media_url}; thumb={thumb_url}",
                    ])
                else:
                    done_platforms = published_by_video.setdefault(video_id, set())
                    yt_platform = (
                        "youtube_shorts" if media_format == "short" else "youtube_long"
                    )

                    yt_url = ""
                    if yt_platform not in done_platforms:
                        yt_url = upload_to_youtube(
                            mp4_path=out_mp4,
                            access_token=yt_access_token,
                            title=yt_title,
                            description=yt_description,
                            tags_csv=yt_tags,
                            is_short=(media_format == "short"),
                        )
                        if thumb_path.exists():
                            try:
                                upload_youtube_thumbnail(
                                    yt_url, thumb_path, yt_access_token
                                )
                                print(f"{video_id}: custom YouTube thumbnail uploaded")
                            except Exception as thumb_exc:
                                print(
                                    f"{video_id}: thumbnail upload warning ({thumb_exc})",
                                    file=sys.stderr,
                                )

                        analytics.append_row([
                            now_iso,
                            video_id,
                            yt_platform,
                            0,
                            0,
                            0,
                            0,
                            f"url={yt_url}; media={media_url}; thumb={thumb_url}",
                        ])
                        done_platforms.add(yt_platform)
                    else:
                        print(f"{video_id}: skipping {yt_platform} (already logged)")

                    if media_format == "short":
                        if "facebook_reels" not in done_platforms:
                            fb_url = upload_to_facebook_reel(
                                mp4_path=out_mp4,
                                page_id=fb_page_id,
                                page_token=fb_page_token,
                                caption=ig_fb_caption,
                            )
                            analytics.append_row([
                                now_iso,
                                video_id,
                                "facebook_reels",
                                0,
                                0,
                                0,
                                0,
                                f"url={fb_url}",
                            ])
                            done_platforms.add("facebook_reels")
                        else:
                            print(f"{video_id}: skipping facebook_reels (already logged)")

                        if "instagram_reels" not in done_platforms:
                            ig_url = upload_to_instagram_reel(
                                ig_user_id=ig_user_id,
                                page_token=fb_page_token,
                                video_url=media_url,
                                caption=ig_fb_caption,
                            )
                            analytics.append_row([
                                now_iso,
                                video_id,
                                "instagram_reels",
                                0,
                                0,
                                0,
                                0,
                                f"url={ig_url}",
                            ])
                            done_platforms.add("instagram_reels")
                        else:
                            print(f"{video_id}: skipping instagram_reels (already logged)")

                    planner.update_cell(row_num, status_col, "PUBLISHED")
        except Exception as exc:
            planner.update_cell(row_num, status_col, "FAILED")
            print(f"Error processing {video_id}: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
