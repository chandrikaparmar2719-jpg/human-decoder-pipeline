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


def _log_volume_stats(label: str, audio_path: Path) -> None:
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-i",
                str(audio_path),
                "-af",
                "volumedetect",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        lines = [
            ln.strip()
            for ln in (proc.stderr or "").splitlines()
            if "mean_volume:" in ln or "max_volume:" in ln
        ]
        if lines:
            print(f"[audio-check] {label}: " + " | ".join(lines))
    except Exception:
        pass


def _prep_narration_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "Human Decoder").strip())
    cleaned = re.sub(r"\.{2,}", "...", cleaned)
    return cleaned


async def _synth_tts_with_timings(
    text: str,
    voice: str,
    out_mp3: Path,
    rate: str = "-8%",
    pitch: str = "-2Hz",
) -> list[dict]:
    prepared = _prep_narration_text(text)
    communicate = edge_tts.Communicate(
        text=prepared,
        voice=voice,
        rate=rate,
        pitch=pitch,
    )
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
    words: list[dict],
    total_duration: float,
    max_words: int = 4,
    wrap_width: int = 24,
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
    script_body: str,
    total_duration: float,
    max_words: int = 4,
    wrap_width: int = 24,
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
    rate: str = "-8%",
    pitch: str = "-2Hz",
) -> float:
    text = _prep_narration_text(script_body)
    provider = os.environ.get("TTS_PROVIDER", "auto").strip().lower()
    cues: list[dict] = []

    if provider in ("auto", "edge"):
        try:
            words = asyncio.run(
                _synth_tts_with_timings(text, voice, out_mp3, rate=rate, pitch=pitch)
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


def _generate_procedural_ambient_bed(out_mp3: Path, duration: float) -> bool:
    """Create a louder, speaker-audible ambient chord bed via FFmpeg."""
    total_dur = max(duration + 2.0, 6.0)
    filter_complex = (
        f"aevalsrc=0.42*sin(2*PI*130.81*t)+0.32*sin(2*PI*196.00*t)+0.24*sin(2*PI*261.63*t)+0.16*sin(2*PI*392.00*t):"
        f"s=44100:d={total_dur:.2f},"
        f"highpass=f=120,lowpass=f=2200,tremolo=f=0.22:d=0.35,"
        f"afade=t=in:st=0:d=1.0,afade=t=out:st={max(total_dur - 1.5, 0.0):.2f}:d=1.5[bed]"
    )
    try:
        _run(
            [
                "ffmpeg",
                "-y",
                "-filter_complex",
                filter_complex,
                "-map",
                "[bed]",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "2",
                str(out_mp3),
            ],
            timeout=180,
        )
        ok = out_mp3.exists() and out_mp3.stat().st_size > 0
        if ok:
            print(
                f"Generated procedural ambient bed: {out_mp3.name} ({out_mp3.stat().st_size} bytes)"
            )
        return ok
    except Exception as exc:
        print(f"Procedural ambient bed failed ({exc})")
        return False


def mix_ambient_bed(
    voice_mp3: Path,
    out_mp3: Path,
    work_dir: Path,
    music_path: str | Path | None = None,
    volume: float = 0.65,
    mode: str = "procedural",
) -> Path:
    mode_clean = (mode or "procedural").strip().lower()
    print(
        f"Ambient mix config: mode={mode_clean}, path={music_path or '<none>'}, volume={volume}"
    )
    if mode_clean in ("off", "none", "false", "0"):
        return voice_mp3

    duration = _probe_duration(voice_mp3)
    src: Path | None = None

    candidate = Path(music_path).expanduser() if music_path else None
    if candidate and candidate.exists() and candidate.is_file():
        src = candidate
    elif mode_clean == "procedural":
        generated = work_dir / "ambient_procedural.mp3"
        if _generate_procedural_ambient_bed(generated, duration):
            src = generated

    if not src:
        print("Ambient music source unavailable; using dry voiceover")
        return voice_mp3

    vol = max(0.55, min(float(volume), 1.0))
    fade_out_start = max(duration - 1.5, 0.0)
    mixed_out = work_dir / out_mp3.name

    filter_complex = (
        f"[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume=0.90[voice];"
        f"[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
        f"volume={vol:.3f},afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_start:.2f}:d=1.5,"
        f"atrim=0:{duration:.2f},asetpts=PTS-STARTPTS[bed];"
        f"[voice][bed]amix=inputs=2:duration=first:weights=1.0 1.0:normalize=0,"
        f"loudnorm=I=-14:TP=-1.0:LRA=11[out]"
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
                "-b:a",
                "192k",
                str(mixed_out),
            ],
            timeout=300,
        )
        _log_volume_stats("voiceover_dry", voice_mp3)
        _log_volume_stats("ambient_bed_raw", src)
        _log_volume_stats("voiceover_mixed", mixed_out)
        print(
            f"Ambient music mixed successfully -> {mixed_out.name} (effective vol={vol:.3f})"
        )
        return mixed_out
    except Exception as exc:
        print(f"Ambient music mix failed ({exc}); falling back to dry voiceover")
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
