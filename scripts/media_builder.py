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
) -> float:
    text = (script_body or "Human Decoder").strip()
    provider = os.environ.get("TTS_PROVIDER", "auto").strip().lower()
    cues: list[dict] = []

    if provider in ("auto", "edge"):
        try:
            words = asyncio.run(_synth_tts_with_timings(text, voice, out_mp3))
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
