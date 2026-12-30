import asyncio
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path
import edge_tts
import requests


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
    text: str, voice: str, out_mp3: Path
) -> list[dict]:
    communicate = edge_tts.Communicate(text=text, voice=voice)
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
    words: list[dict], total_duration: float, max_words: int = 4
) -> list[dict]:
    if not words:
        return []
    cues: list[dict] = []
    for i in range(0, len(words), max_words):
        grp = words[i : i + max_words]
        start_t = grp[0]["start"]
        if i + max_words < len(words):
            end_t = max(grp[-1]["end"], words[i + max_words]["start"])
        else:
            end_t = max(grp[-1]["end"], total_duration)
        phrase = " ".join(w["text"] for w in grp)
        wrapped = textwrap.fill(phrase, width=24)
        cues.append({"start": start_t, "end": max(end_t, start_t + 0.25), "text": wrapped})
    return cues


def _build_fallback_cues(script_body: str, total_duration: float) -> list[dict]:
    cleaned = re.sub(r"\s+", " ", (script_body or "").strip())
    if not cleaned:
        return []
    words = cleaned.split()
    groups = [words[i : i + 4] for i in range(0, len(words), 4)]
    weights = [max(sum(len(w) for w in g), 1) for g in groups]
    total_w = sum(weights)

    cues: list[dict] = []
    cursor = 0.0
    for idx, (grp, w) in enumerate(zip(groups, weights)):
        seg_dur = total_duration * (w / total_w)
        start_t = cursor
        end_t = total_duration if idx == len(groups) - 1 else cursor + seg_dur
        cursor = end_t
        wrapped = textwrap.fill(" ".join(grp), width=24)
        cues.append({"start": start_t, "end": max(end_t, start_t + 0.25), "text": wrapped})
    return cues


def synthesize_voiceover(
    script_body: str,
    out_mp3: Path,
    voice: str,
    cues_out: Path | None = None,
) -> float:
    text = (script_body or "Human Decoder").strip()
    provider = os.environ.get("TTS_PROVIDER", "auto").strip().lower()
    cues: list[dict] = []

    if provider in ("auto", "edge"):
        try:
            words = asyncio.run(_synth_tts_with_timings(text, voice, out_mp3))
            duration = _probe_duration(out_mp3)
            cues = _build_timed_cues_from_words(words, duration, max_words=4)
            if not cues:
                cues = _build_fallback_cues(text, duration)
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
            cues = _build_fallback_cues(text, duration)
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
    cues = _build_fallback_cues(text, duration)
    if cues_out:
        cues_out.write_text(json.dumps(cues), encoding="utf-8")
    return duration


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


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
        .strip()
    )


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
        cues = _build_fallback_cues(script_body, duration)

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
) -> Path:
    merged_video, _ = _build_concat_video(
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
    vf_filter = (
        "drawbox=x=0:y=40:w=iw:h=110:color=black@0.45:t=fill,"
        f"drawtext=textfile='{_escape_filter_path(title_file)}':"
        "fontcolor=white:fontsize=40:x=60:y=75:box=0"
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
            vf_filter,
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


def upload_video_to_github_release(
    mp4_path: Path,
    video_id: str,
    repo: str,
    token: str,
    tag: str = "media-renders",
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

    asset_name = f"{video_id}.mp4"

    assets_resp = requests.get(
        f"{base_url}/{release_id}/assets", headers=headers, timeout=30
    )
    assets_resp.raise_for_status()
    for asset in assets_resp.json():
        if asset.get("name") == asset_name:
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
                "Content-Type": "video/mp4",
            },
            params={"name": asset_name},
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
