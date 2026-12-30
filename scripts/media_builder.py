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


async def _synth_tts(text: str, voice: str, out_mp3: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(out_mp3))


def synthesize_voiceover(script_body: str, out_mp3: Path, voice: str) -> float:
    text = (script_body or "Human Decoder").strip()
    provider = os.environ.get("TTS_PROVIDER", "auto").strip().lower()

    if provider in ("auto", "edge"):
        try:
            asyncio.run(_synth_tts(text, voice, out_mp3))
            return _probe_duration(out_mp3)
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
            return _probe_duration(out_mp3)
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
    return _probe_duration(out_mp3)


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


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
        .strip()
    )


def _wrap_text(text: str, width: int, max_lines: int | None = None) -> str:
    lines = textwrap.wrap(re.sub(r"\s+", " ", (text or "").strip()), width=width)
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
    return "\n".join(lines)


def _split_subtitle_chunks(
    script_body: str, max_chars_per_line: int = 26, max_lines: int = 2
) -> list[str]:
    cleaned = re.sub(r"\s+", " ", (script_body or "").strip())
    if not cleaned:
        return []

    wrapped_lines = textwrap.wrap(cleaned, width=max_chars_per_line)
    chunks: list[str] = []
    for i in range(0, len(wrapped_lines), max_lines):
        chunks.append("\n".join(wrapped_lines[i : i + max_lines]))
    return chunks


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

    hook_wrapped = _wrap_text(hook_title or "Human Decoder", width=24, max_lines=2)
    hook_escaped = _escape_drawtext(hook_wrapped)
    filters = [
        "drawbox=x=0:y=110:w=iw:h=250:color=black@0.55:t=fill",
        (
            f"drawtext=text='{hook_escaped}':fontcolor=white:fontsize=50:"
            "line_spacing=12:x=(w-text_w)/2:y=110+(250-text_h)/2:box=0"
        ),
    ]

    chunks = _split_subtitle_chunks(script_body, max_chars_per_line=26, max_lines=2)
    if chunks:
        seg_dur = duration / len(chunks)
        filters.append("drawbox=x=0:y=ih-380:w=iw:h=240:color=black@0.6:t=fill")
        for idx, chunk in enumerate(chunks):
            start_t = idx * seg_dur
            end_t = duration if idx == len(chunks) - 1 else (idx + 1) * seg_dur
            sub_escaped = _escape_drawtext(chunk)
            filters.append(
                f"drawtext=text='{sub_escaped}':fontcolor=yellow:fontsize=38:"
                "line_spacing=12:x=(w-text_w)/2:y=(h-380)+(240-text_h)/2:box=0:"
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

    title_escaped = _escape_drawtext(hook_title or "Human Decoder")
    vf_filter = (
        "drawbox=x=0:y=40:w=iw:h=110:color=black@0.45:t=fill,"
        f"drawtext=text='{title_escaped}':fontcolor=white:fontsize=40:"
        "x=60:y=75:box=0"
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
