import asyncio
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path
import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont


def _run(cmd: list[str], timeout: int = 900) -> None:
    subprocess.run(cmd, check=True, timeout=timeout)


def _probe_duration(media_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        text=True,
    ).strip()
    return max(float(out or 15.0), 1.0)


async def _synth_tts_with_timings(
    text: str, voice: str, out_mp3: Path, rate: str = "-6%"
) -> list[dict]:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    word_events: list[dict] = []

    with open(out_mp3, "wb") as audio_fh:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                audio_fh.write(chunk["data"])
            elif ctype == "WordBoundary":
                offset_sec = chunk["offset"] / 10_000_000.0
                dur_sec = chunk["duration"] / 10_000_000.0
                word_text = (chunk.get("text") or "").strip()
                if word_text:
                    word_events.append(
                        {
                            "text": word_text,
                            "start": offset_sec,
                            "end": offset_sec + max(dur_sec, 0.08),
                        }
                    )
    return word_events


def _build_timed_cues_from_words(
    words: list[dict], total_duration: float, max_words: int = 4, wrap_width: int = 24
) -> list[dict]:
    if not words:
        return []

    groups: list[list[dict]] = []
    current: list[dict] = []

    for idx, word in enumerate(words):
        current.append(word)
        token = word["text"]
        next_word = words[idx + 1] if idx + 1 < len(words) else None
        gap = (next_word["start"] - word["end"]) if next_word else 0.0

        hit_sentence_end = bool(re.search(r"[.!?][\"')\]]*$", token))
        hit_clause_end = len(current) >= 4 and bool(
            re.search(r"[,;:][\"')\]]*$", token)
        )
        hit_pause = len(current) >= 2 and gap >= 0.45
        hit_cap = len(current) >= max_words

        if (
            hit_sentence_end
            or hit_clause_end
            or hit_pause
            or hit_cap
            or next_word is None
        ):
            groups.append(current)
            current = []

    cues: list[dict] = []
    for i, grp in enumerate(groups):
        start_t = grp[0]["start"]
        if i + 1 < len(groups):
            next_start = groups[i + 1][0]["start"]
            end_t = max(
                grp[-1]["end"] + 0.12, min(next_start - 0.04, grp[-1]["end"] + 0.5)
            )
            if end_t <= start_t:
                end_t = next_start
        else:
            end_t = max(grp[-1]["end"], total_duration)

        phrase = " ".join(w["text"] for w in grp)
        wrapped = textwrap.fill(phrase, width=wrap_width)
        cues.append(
            {"start": start_t, "end": max(end_t, start_t + 0.35), "text": wrapped}
        )
    return cues


def _split_clauses_for_fallback(script_body: str, max_words: int) -> list[list[str]]:
    cleaned = re.sub(r"\s+", " ", (script_body or "").strip())
    if not cleaned:
        return []
    raw_clauses = re.split(r"(?<=[.!?,;:])\s+", cleaned)
    groups: list[list[str]] = []
    for clause in raw_clauses:
        words = clause.split()
        if not words:
            continue
        for i in range(0, len(words), max_words):
            groups.append(words[i : i + max_words])
    return groups


def _build_fallback_cues(
    script_body: str, total_duration: float, max_words: int = 4, wrap_width: int = 24
) -> list[dict]:
    groups = _split_clauses_for_fallback(script_body, max_words=max_words)
    if not groups:
        return []
    weights = [max(sum(len(w) for w in g), 1) for g in groups]
    total_w = sum(weights)

    cues: list[dict] = []
    cursor = 0.0
    for idx, (grp, w) in enumerate(zip(groups, weights)):
        seg_dur = total_duration * (w / total_w)
        start_t = cursor
        end_t = total_duration if idx == len(groups) - 1 else cursor + seg_dur
        cursor = end_t
        wrapped = textwrap.fill(" ".join(grp), width=wrap_width)
        cues.append(
            {"start": start_t, "end": max(end_t, start_t + 0.35), "text": wrapped}
        )
    return cues


def synthesize_voiceover(
    script_body: str,
    out_mp3: Path,
    voice: str,
    cues_out: Path | None = None,
    max_words: int = 4,
    wrap_width: int = 24,
    rate: str = "-6%",
) -> float:
    text = (script_body or "Human Decoder").strip()
    provider = os.environ.get("TTS_PROVIDER", "auto").strip().lower()
    cues: list[dict] = []

    if provider in ("auto", "edge"):
        try:
            words = asyncio.run(
                _synth_tts_with_timings(text, voice, out_mp3, rate=rate)
            )
            duration = _probe_duration(out_mp3)
            cues = _build_timed_cues_from_words(
                words, duration, max_words=max_words, wrap_width=wrap_width
            )
            if not cues:
                cues = _build_fallback_cues(
                    text, duration, max_words=max_words, wrap_width=wrap_width
                )
            if cues_out:
                cues_out.write_text(json.dumps(cues), encoding="utf-8")
            return duration
        except Exception as exc:
            print(f"edge-tts failed ({exc}); trying gTTS fallback")
            if provider == "edge":
                raise

    if provider in ("auto", "gtts"):
        try:
            from gtts import gTTS

            lang = "hi" if voice.lower().startswith("hi-") else "en"
            tld = (
                "co.in"
                if voice.lower().endswith("inneural") or "-in-" in voice.lower()
                else "com"
            )
            tts = gTTS(text=text, lang=lang, tld=tld)
            tts.save(str(out_mp3))
            duration = _probe_duration(out_mp3)
            cues = _build_fallback_cues(
                text, duration, max_words=max_words, wrap_width=wrap_width
            )
            if cues_out:
                cues_out.write_text(json.dumps(cues), encoding="utf-8")
            return duration
        except Exception as exc:
            print(f"gTTS failed ({exc}); falling back to silent audio")
            if provider == "gtts":
                raise

    _run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "15",
            "-q:a",
            "9",
            str(out_mp3),
        ]
    )
    duration = _probe_duration(out_mp3)
    cues = _build_fallback_cues(
        text, duration, max_words=max_words, wrap_width=wrap_width
    )
    if cues_out:
        cues_out.write_text(json.dumps(cues), encoding="utf-8")
    return duration


def mix_ambient_bed(
    voice_mp3: Path,
    out_mp3: Path,
    work_dir: Path,
    music_path: str | Path | None = None,
    volume: float = 0.08,
) -> Path:
    """Layer a low-volume looping ambient bed under the voiceover without blocking on failure."""
    src = Path(music_path).expanduser() if music_path else None
    if not src or not src.exists() or not src.is_file():
        return voice_mp3

    duration = _probe_duration(voice_mp3)
    vol = max(0.0, min(float(volume), 0.5))
    fade_out_start = max(duration - 1.5, 0.0)
    mixed_out = work_dir / out_mp3.name

    filter_complex = (
        f"[1:a]aloop=loop=-1:size=2e+09,volume={vol:.3f},"
        f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_start:.2f}:d=1.5,"
        f"atrim=0:{duration:.2f},asetpts=PTS-STARTPTS[bed];"
        f"[0:a]volume=1.0[voice];"
        f"[voice][bed]amix=inputs=2:duration=first:dropout_transition=2[out]"
    )

    try:
        _run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(voice_mp3),
                "-stream_loop",
                "-1",
                "-i",
                str(src),
                "-filter_complex",
                filter_complex,
                "-map",
                "[out]",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "3",
                str(mixed_out),
            ],
            timeout=300,
        )
        return mixed_out
    except Exception as exc:
        print(f"Ambient music mix skipped ({exc}); using dry voiceover")
        return voice_mp3


def download_clips(urls: list[str], work_dir: Path, limit: int = 3) -> list[Path]:
    downloaded: list[Path] = []
    for idx, url in enumerate(urls[:limit]):
        dest = work_dir / f"clip_{idx}.mp4"
        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
        downloaded.append(dest)
    return downloaded


def _escape_filter_path(path: Path) -> str:
    s = str(path.resolve())
    return s.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _format_srt_ts(seconds: float) -> str:
    ms = max(int(round(seconds * 1000.0)), 0)
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _write_srt(cues: list[dict], srt_path: Path) -> None:
    blocks: list[str] = []
    for idx, cue in enumerate(cues, start=1):
        text = (cue.get("text") or "").strip()
        if not text:
            continue
        start = _format_srt_ts(float(cue["start"]))
        end = _format_srt_ts(max(float(cue["end"]), float(cue["start"]) + 0.35))
        blocks.append(f"{idx}\n{start} --> {end}\n{text}\n")
    srt_path.write_text("\n".join(blocks), encoding="utf-8")


def _build_concat_video(
    clip_paths: list[Path],
    audio_path: Path,
    work_dir: Path,
    width: int,
    height: int,
    min_clip_sec: float,
    bg_color: str,
    timeout: int,
) -> tuple[Path, float]:
    duration = _probe_duration(audio_path)
    normalized: list[Path] = []

    if clip_paths:
        per_clip = max(duration / len(clip_paths), min_clip_sec)
        for idx, clip in enumerate(clip_paths):
            norm = work_dir / f"norm_{idx}.mp4"
            _run(
                [
                    "ffmpeg",
                    "-y",
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(clip),
                    "-t",
                    f"{per_clip:.2f}",
                    "-vf",
                    (
                        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                        f"crop={width}:{height},fps=30"
                    ),
                    "-an",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    str(norm),
                ],
                timeout=timeout,
            )
            normalized.append(norm)
    else:
        bg = work_dir / "bg.mp4"
        _run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={bg_color}:s={width}x{height}:d={duration:.2f}:r=30",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                str(bg),
            ],
            timeout=timeout,
        )
        normalized.append(bg)

    concat_list = work_dir / "inputs.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.resolve()}'" for p in normalized) + "\n",
        encoding="utf-8",
    )

    merged_video = work_dir / "merged_video.mp4"
    _run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-t",
            f"{duration:.2f}",
            "-c:v",
            "copy",
            str(merged_video),
        ],
        timeout=timeout,
    )
    return merged_video, duration


def render_vertical_reel(
    clip_paths: list[Path],
    audio_path: Path,
    hook_title: str,
    out_mp4: Path,
    work_dir: Path,
    script_body: str = "",
    cues_path: Path | None = None,
) -> Path:
    merged_video, duration = _build_concat_video(
        clip_paths=clip_paths,
        audio_path=audio_path,
        work_dir=work_dir,
        width=1080,
        height=1920,
        min_clip_sec=3.0,
        bg_color="0x0f172a",
        timeout=600,
    )

    hook_text = textwrap.fill(
        re.sub(r"\s+", " ", (hook_title or "Human Decoder").strip()), width=24
    )
    hook_file = work_dir / "hook.txt"
    hook_file.write_text(hook_text, encoding="utf-8")

    filters = [
        "drawbox=x=0:y=110:w=iw:h=250:color=black@0.55:t=fill",
        (
            f"drawtext=textfile='{_escape_filter_path(hook_file)}':"
            "fontcolor=white:fontsize=50:line_spacing=12:"
            "x=(w-text_w)/2:y=110+(250-text_h)/2:box=0"
        ),
    ]

    cues: list[dict] = []
    if cues_path and cues_path.exists():
        cues = json.loads(cues_path.read_text(encoding="utf-8"))
    if not cues:
        cues = _build_fallback_cues(script_body, duration, max_words=4, wrap_width=24)

    if cues:
        filters.append("drawbox=x=0:y=ih-380:w=iw:h=240:color=black@0.6:t=fill")
        for idx, cue in enumerate(cues):
            cue_file = work_dir / f"cue_{idx}.txt"
            cue_file.write_text(cue["text"], encoding="utf-8")
            start_t = float(cue["start"])
            end_t = float(cue["end"])
            filters.append(
                f"drawtext=textfile='{_escape_filter_path(cue_file)}':"
                "fontcolor=yellow:fontsize=44:line_spacing=12:"
                "x=(w-text_w)/2:y=(h-380)+(240-text_h)/2:box=0:"
                f"enable='between(t,{start_t:.2f},{end_t:.2f})'"
            )

    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(merged_video),
            "-i",
            str(audio_path),
            "-vf",
            ",".join(filters),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "22",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout=600,
    )
    return out_mp4


def render_long_video(
    clip_paths: list[Path],
    audio_path: Path,
    hook_title: str,
    out_mp4: Path,
    work_dir: Path,
    script_body: str = "",
    cues_path: Path | None = None,
) -> Path:
    merged_video, duration = _build_concat_video(
        clip_paths=clip_paths,
        audio_path=audio_path,
        work_dir=work_dir,
        width=1920,
        height=1080,
        min_clip_sec=10.0,
        bg_color="0x111827",
        timeout=1800,
    )

    title_file = work_dir / "long_title.txt"
    title_file.write_text(
        re.sub(r"\s+", " ", (hook_title or "Human Decoder").strip()), encoding="utf-8"
    )

    cues: list[dict] = []
    if cues_path and cues_path.exists():
        cues = json.loads(cues_path.read_text(encoding="utf-8"))
    if not cues:
        cues = _build_fallback_cues(script_body, duration, max_words=8, wrap_width=52)

    filters = [
        "drawbox=x=0:y=40:w=iw:h=110:color=black@0.45:t=fill",
        (
            f"drawtext=textfile='{_escape_filter_path(title_file)}':"
            "fontcolor=white:fontsize=40:x=60:y=75:box=0"
        ),
    ]

    if cues:
        srt_path = work_dir / "subs.srt"
        _write_srt(cues, srt_path)
        srt_escaped = _escape_filter_path(srt_path)
        filters.append(
            f"subtitles='{srt_escaped}':force_style='PlayResX=1920,PlayResY=1080,FontSize=44,PrimaryColour=&H0000FFFF,BackColour=&H99000000,OutlineColour=&H00000000,BorderStyle=4,Outline=0,Shadow=0,Alignment=2,MarginV=56'"
        )

    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(merged_video),
            "-i",
            str(audio_path),
            "-vf",
            ",".join(filters),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "24",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout=1800,
    )
    return out_mp4


def generate_thumbnail(
    video_path: Path,
    title_text: str,
    out_jpg: Path,
    work_dir: Path,
    seek_sec: float = 3.0,
) -> Path:
    raw_frame = work_dir / f"thumb_raw_{out_jpg.stem}.jpg"
    _run(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{max(seek_sec, 0.0):.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720",
            str(raw_frame),
        ],
        timeout=120,
    )

    base = Image.open(raw_frame).convert("RGBA")
    width, height = base.size

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw_ov = ImageDraw.Draw(overlay)
    scrim_end = int(width * 0.72)
    for x in range(scrim_end):
        alpha = int(215 * (1.0 - (x / scrim_end) ** 1.4))
        draw_ov.line([(x, 0), (x, height)], fill=(10, 14, 24, alpha))
    combined = Image.alpha_composite(base, overlay)

    draw = ImageDraw.Draw(combined)
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    try:
        font = ImageFont.truetype(font_path, 76)
    except OSError:
        font = ImageFont.load_default()

    cleaned = re.sub(r"\s+", " ", (title_text or "Human Decoder").strip()).upper()
    words = cleaned.split()
    short_title = " ".join(words[:7])
    lines = textwrap.wrap(short_title, width=14)[:3]

    line_height = 92
    total_text_h = len(lines) * line_height
    start_y = max((height - total_text_h) // 2, 60)
    start_x = 72

    for idx, line in enumerate(lines):
        y = start_y + idx * line_height
        color = (255, 224, 60, 255) if idx == len(lines) - 1 else (255, 255, 255, 255)
        draw.text((start_x + 3, y + 3), line, font=font, fill=(0, 0, 0, 180))
        draw.text((start_x, y), line, font=font, fill=color)

    combined.convert("RGB").save(out_jpg, format="JPEG", quality=90, optimize=True)
    return out_jpg


def upload_video_to_github_release(
    mp4_path: Path,
    video_id: str,
    repo: str,
    token: str,
    tag: str = "media-renders",
    content_type: str = "video/mp4",
    asset_name: str | None = None,
) -> str:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base_url = f"https://api.github.com/repos/{repo}/releases"

    rel_resp = requests.get(f"{base_url}/tags/{tag}", headers=headers, timeout=30)
    if rel_resp.status_code == 404:
        rel_resp = requests.post(
            base_url,
            headers=headers,
            json={
                "tag_name": tag,
                "name": "Human Decoder Rendered Media",
                "draft": False,
                "prerelease": False,
            },
            timeout=30,
        )
    rel_resp.raise_for_status()
    release_data = rel_resp.json()
    release_id = release_data["id"]
    upload_url = release_data["upload_url"].split("{", 1)[0]

    final_name = asset_name or f"{video_id}.mp4"

    assets_resp = requests.get(
        f"{base_url}/{release_id}/assets", headers=headers, timeout=30
    )
    assets_resp.raise_for_status()
    for asset in assets_resp.json():
        if asset.get("name") == final_name:
            requests.delete(
                f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}",
                headers=headers,
                timeout=30,
            ).raise_for_status()

    with open(mp4_path, "rb") as fh:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": content_type,
            },
            params={"name": final_name},
            data=fh,
            timeout=600,
        )
    up_resp.raise_for_status()
    asset_info = up_resp.json()
    download_url = asset_info.get("browser_download_url")
    if not download_url:
        raise RuntimeError(
            f"Release upload succeeded without browser_download_url: {json.dumps(asset_info)}"
        )
    return download_url
```[cite: 8]

```python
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
    ambient_music_path = os.environ.get("AMBIENT_MUSIC_PATH", "").strip()
    ambient_music_volume = float(os.environ.get("AMBIENT_MUSIC_VOLUME", "0.08"))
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
            if status != "PUBLISHED" and len(published_by_video.get(vid, set())) >= (
                3 if str(row.get("format", "short")).strip().lower() != "long" else 1
            ):
                planner.update_cell(idx, status_col, "PUBLISHED")
                print(f"{vid}: already has all platform rows in Platform_Analytics; marking PUBLISHED")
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
                )
                mixed_audio_path = mix_ambient_bed(
                    voice_mp3=audio_path,
                    out_mp3=work_dir / "voiceover_mixed.mp3",
                    work_dir=work_dir,
                    music_path=ambient_music_path,
                    volume=ambient_music_volume,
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
