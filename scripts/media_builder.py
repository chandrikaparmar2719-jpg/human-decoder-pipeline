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
        filters.append("drawbox=x=0:y=ih-190:w=iw:h=155:color=black@0.58:t=fill")
        filters.append(
            f"subtitles='{srt_escaped}':force_style='FontSize=24,PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=36'"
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
