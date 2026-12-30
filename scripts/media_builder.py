import asyncio
import json
import os
import subprocess
from pathlib import Path
import edge_tts
import requests


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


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
        .replace("\n", " ")
        .strip()
    )


def render_vertical_reel(
    clip_paths: list[Path],
    audio_path: Path,
    hook_title: str,
    out_mp4: Path,
    work_dir: Path,
) -> Path:
    duration = _probe_duration(audio_path)
    normalized: list[Path] = []

    if clip_paths:
        per_clip = max(duration / len(clip_paths), 3.0)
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
                    "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30",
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
                ]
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
                f"color=c=0x0f172a:s=1080x1920:d={duration:.2f}:r=30",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                str(bg),
            ]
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
        ]
    )

    hook_escaped = _escape_drawtext(hook_title or "Human Decoder")
    vf_filter = (
        "drawbox=x=0:y=120:w=iw:h=220:color=black@0.55:t=fill,"
        f"drawtext=text='{hook_escaped}':fontcolor=white:fontsize=54:"
        "x=(w-text_w)/2:y=195:box=0"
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
        ]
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

    # Replace existing asset with the same video_id so re-runs stay idempotent.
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
            timeout=300,
        )
    up_resp.raise_for_status()
    asset_info = up_resp.json()
    download_url = asset_info.get("browser_download_url")
    if not download_url:
        raise RuntimeError(f"Release upload succeeded without browser_download_url: {json.dumps(asset_info)}")
    return download_url
