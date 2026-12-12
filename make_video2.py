import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

# ==============================================================================
# CONFIGURATION (safe output names so existing project files stay untouched)
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent

VIDEO_A = BASE_DIR / "20261212_204313.mp4"
VIDEO_B = BASE_DIR / "20261212_205120.mp4"
MERGED_NO_SILENCE = BASE_DIR / "merged_trimmed_2.mp4"
SRT_OUTPUT = BASE_DIR / "subtitles_2.srt"
ASS_OUTPUT = BASE_DIR / "subtitles_2.ass"
FINAL_OUTPUT = BASE_DIR / "final_tiktok_2.mp4"
FONTS_DIR = BASE_DIR / "fonts"

# Optional end cutoff per filename (in seconds)
TRIM_END_SEC: dict[str, float] = {
    "20261212_204313.mp4": 213.0,  # 03:33 - cuts cleanly after "Svenska kulturfonden."
}

# Silence removal settings
MIN_PAUSE_SEC = 1.0      # Lower to 0.7-0.8 if pauses with breaths remain
SILENCE_DB = "-32dB"     # Slightly stricter to catch quiet breaths between sentences
PAD_SPEECH_SEC = 0.12    # Keep 120ms around speech so consonants aren't clipped

# Transcription & subtitle pacing
WHISPER_MODEL = "medium" # "small" = faster, "medium" = good Swedish, "large-v3" = best Swedish
TARGET_LANGUAGE = "sv"
INITIAL_PROMPT = (
    "Korea, KAIST, Aalto-studerande, Tekniska Föreningen i Finland, "
    "Svenska kulturfonden, Teknologföreningen, Kylian Mbappé, TikTok, "
    "end of an era, editing skills, content, efforten, jättekiva, kiva, "
    "far på utbyte, finlandssvensk."
)
MAX_WORDS_PER_CUE = 6    # Shorter chunks = snappier TikTok pacing
MAX_CHARS_PER_CUE = 34
WORD_GAP_SPLIT_SEC = 0.45

# TikTok classic white-with-black-outline subtitle styling (1080x1920)
FONT_NAME = "TikTok Sans"
FONT_SIZE = 74
OUTLINE_WIDTH = 6
MARGIN_V = 380           # Keeps captions safely above TikTok's bottom UI


def check_tools() -> None:
    """Verify that ffmpeg and ffprobe are available on PATH."""
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required tool '{tool}' not found on PATH.")


def probe_video_info(video_path: Path) -> tuple[float, float]:
    """Return (duration_seconds, fps) for a video using ffprobe."""
    if not video_path.exists():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    duration = float(data["format"]["duration"])

    fps = 30.0
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            rate_str = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "30/1"
            if "/" in rate_str:
                num, den = rate_str.split("/", 1)
                if float(den) > 0:
                    fps = float(num) / float(den)
            else:
                fps = float(rate_str)
            break

    # Snap common phone rates cleanly to 30 or 60
    target_fps = 60.0 if fps >= 45.0 else 30.0
    return duration, target_fps


def detect_speech_segments(
    video_path: Path,
    duration: float,
    min_pause: float = MIN_PAUSE_SEC,
    noise_db: str = SILENCE_DB,
    pad_sec: float = PAD_SPEECH_SEC,
) -> list[tuple[float, float]]:
    """Use FFmpeg silencedetect to return active (start, end) segments without pauses > min_pause."""
    cmd = [
        "ffmpeg",
        "-i",
        str(video_path),
        "-t",
        f"{duration:.3f}",
        "-af",
        f"silencedetect=noise={noise_db}:d={min_pause}",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    stderr = proc.stderr

    silence_starts = [
        float(m.group(1)) for m in re.finditer(r"silence_start:\s*([0-9.]+)", stderr)
    ]
    silence_ends = [
        float(m.group(1)) for m in re.finditer(r"silence_end:\s*([0-9.]+)", stderr)
    ]

    silences: list[tuple[float, float]] = []
    for i, s_start in enumerate(silence_starts):
        s_end = silence_ends[i] if i < len(silence_ends) else duration
        if (s_end - s_start) >= min_pause:
            silences.append((max(0.0, s_start), min(duration, s_end)))

    keep: list[tuple[float, float]] = []
    cursor = 0.0
    for s_start, s_end in silences:
        if s_start > cursor:
            seg_start = max(0.0, cursor - pad_sec) if cursor > 0 else 0.0
            seg_end = min(duration, s_start + pad_sec)
            if seg_end - seg_start > 0.05:
                keep.append((seg_start, seg_end))
        cursor = max(cursor, s_end)

    if cursor < duration:
        seg_start = max(0.0, cursor - pad_sec) if cursor > 0 else 0.0
        if duration - seg_start > 0.05:
            keep.append((seg_start, duration))

    if not keep:
        return [(0.0, duration)]

    # Merge overlapping or nearly touching segments
    merged: list[tuple[float, float]] = [keep[0]]
    for start, end in keep[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 0.08:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))

    return merged


def concat_trimmed_videos(
    ordered_videos: list[tuple[Path, float]],
    output_path: Path,
    target_fps: float,
) -> None:
    """
    Extract each non-silent segment cleanly to normalized CFR 1080x1920 clips
    and concatenate them to avoid VFR audio/video drift.
    """
    vf_norm = (
        f"scale=1080:1920:force_original_aspect_ratio=decrease,"
        f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        f"setsar=1,fps={int(round(target_fps))},format=yuv420p"
    )

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        segment_files: list[Path] = []
        seg_counter = 0

        for vid_path, dur in ordered_videos:
            segs = detect_speech_segments(vid_path, dur)
            kept_total = sum(e - s for s, e in segs)
            removed = max(0.0, dur - kept_total)
            print(
                f"{vid_path.name}: {dur:.1f}s -> {kept_total:.1f}s "
                f"({len(segs)} segments, removed {removed:.1f}s of pauses)"
            )

            for start, end in segs:
                seg_dur = end - start
                seg_out = tmp_dir / f"seg_{seg_counter:04d}.mp4"
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{start:.3f}",
                    "-i",
                    str(vid_path),
                    "-t",
                    f"{seg_dur:.3f}",
                    "-vf",
                    vf_norm,
                    "-af",
                    "aresample=async=1:first_pts=0",
                    "-c:v",
                    "libx264",
                    "-crf",
                    "18",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-b:a",
                    "192k",
                    str(seg_out),
                ]
                subprocess.run(cmd, check=True)
                segment_files.append(seg_out)
                seg_counter += 1

        concat_list = tmp_dir / "concat_list.txt"
        lines = [f"file '{seg.resolve().as_posix()}'" for seg in segment_files]
        concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Copy normalized video stream, re-encode audio once for seamless joins
        concat_cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(output_path),
        ]
        subprocess.run(concat_cmd, check=True)


def transcribe_swedish_cues(
    video_path: Path,
    model_size: str = WHISPER_MODEL,
) -> list[tuple[float, float, str]]:
    """
    Transcribe speech to Swedish using faster-whisper with word-level timestamps,
    grouped into snappy sentence/clause cues.
    """
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Install 'faster-whisper' first: pip install faster-whisper"
        ) from exc

    print(f"Loading Whisper model '{model_size}' and transcribing in Swedish...")
    model = WhisperModel(model_size, device="auto", compute_type="auto")
    segments, _ = model.transcribe(
        str(video_path),
        language=TARGET_LANGUAGE,
        task="transcribe",
        initial_prompt=INITIAL_PROMPT,
        vad_filter=True,
        word_timestamps=True,
    )

    words: list[tuple[float, float, str]] = []
    for seg in segments:
        if not seg.words:
            text = seg.text.strip()
            if text:
                words.append((seg.start, seg.end, text))
            continue
        for w in seg.words:
            token = w.word.strip()
            if token:
                words.append((float(w.start), float(w.end), token))

    cues: list[tuple[float, float, str]] = []
    buf: list[tuple[float, float, str]] = []

    def flush_buffer() -> None:
        if not buf:
            return
        c_start = buf[0][0]
        c_end = max(buf[-1][1], c_start + 0.25)
        c_text = " ".join(item[2] for item in buf)
        c_text = re.sub(r"\s+([,.!?…])", r"\1", c_text).strip()
        if c_text:
            cues.append((c_start, c_end, c_text))
        buf.clear()

    for w_start, w_end, token in words:
        if buf:
            prev_end = buf[-1][1]
            candidate_text = " ".join([item[2] for item in buf] + [token])
            if (
                (w_start - prev_end) >= WORD_GAP_SPLIT_SEC
                or len(buf) >= MAX_WORDS_PER_CUE
                or len(candidate_text) > MAX_CHARS_PER_CUE
            ):
                flush_buffer()

        buf.append((w_start, w_end, token))
        if re.search(r"[.!?…]$", token):
            flush_buffer()

    flush_buffer()

    # Prevent any timestamp overlap between consecutive cues
    cleaned: list[tuple[float, float, str]] = []
    for i, (s_t, e_t, txt) in enumerate(cues):
        if i + 1 < len(cues):
            next_start = cues[i + 1][0]
            e_t = min(e_t, max(s_t + 0.15, next_start - 0.02))
        cleaned.append((s_t, e_t, txt))

    return cleaned


def format_srt_time(seconds: float) -> str:
    """Format seconds as HH:MM:SS,mmm for SRT."""
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    minutes = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def parse_srt_time(ts: str) -> float:
    """Parse an SRT timestamp string into seconds."""
    h, m, rest = ts.strip().split(":")
    s, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(srt_path: Path) -> list[tuple[float, float, str]]:
    """Load cues from an edited SRT file so subtitles can be re-burned without re-transcribing."""
    content = srt_path.read_text(encoding="utf-8")
    blocks = re.split(r"\r?\n\r?\n+", content.strip())
    cues: list[tuple[float, float, str]] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        time_idx = 1 if "-->" in lines[1] else 0
        if "-->" not in lines[time_idx]:
            continue
        start_str, end_str = lines[time_idx].split("-->")
        text = "\\N".join(lines[time_idx + 1 :])
        cues.append((parse_srt_time(start_str), parse_srt_time(end_str), text))
    return cues


def format_ass_time(seconds: float) -> str:
    """Format seconds as H:MM:SS.cc for ASS."""
    cs_total = max(0, int(round(seconds * 100)))
    hours = cs_total // 360_000
    rem = cs_total % 360_000
    minutes = rem // 6000
    rem %= 6000
    secs = rem // 100
    cs = rem % 100
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def write_srt(cues: list[tuple[float, float, str]], srt_path: Path) -> None:
    """Write cues to an UTF-8 SRT file."""
    lines: list[str] = []
    for idx, (start, end, text) in enumerate(cues, start=1):
        lines.append(str(idx))
        lines.append(f"{format_srt_time(start)} --> {format_srt_time(end)}")
        lines.append(text.replace("\\N", "\n"))
        lines.append("")
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def write_tiktok_ass(cues: list[tuple[float, float, str]], ass_path: Path) -> None:
    """Write ASS file styled as classic white bold TikTok subtitles with crisp black outline."""
    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{FONT_NAME},{FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,{OUTLINE_WIDTH},0,2,70,70,{MARGIN_V},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    # Quick, clean pop-in scale animation (90% -> 104% -> 100% in 130ms)
    pop_tag = r"{\fscx90\fscy90\t(0,75,\fscx104\fscy104)\t(75,130,\fscx100\fscy100)}"
    for start, end, text in cues:
        s_str = format_ass_time(start)
        e_str = format_ass_time(end)
        escaped = text.replace("{", r"\{").replace("}", r"\}")
        events.append(f"Dialogue: 0,{s_str},{e_str},Default,,0,0,0,,{pop_tag}{escaped}")

    ass_path.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")


def burn_ass_subtitles(video_path: Path, ass_path: Path, out_path: Path) -> None:
    """Burn ASS subtitles into video using relative paths (avoids Windows path escaping issues)."""
    ass_rel = ass_path.relative_to(BASE_DIR).as_posix()
    vf_filter = f"ass=filename='{ass_rel}'"
    if FONTS_DIR.exists() and any(FONTS_DIR.iterdir()):
        fonts_rel = FONTS_DIR.relative_to(BASE_DIR).as_posix()
        vf_filter += f":fontsdir='{fonts_rel}'"
    else:
        print(
            f"Note: '{FONTS_DIR.name}/' folder is empty or missing. "
            f"Using system-installed '{FONT_NAME}' if available."
        )

    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path.relative_to(BASE_DIR)),
        "-vf",
        vf_filter,
        "-c:v",
        "libx264",
        "-crf",
        "18",
        "-preset",
        "medium",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        str(out_path.relative_to(BASE_DIR)),
    ]
    subprocess.run(cmd, cwd=BASE_DIR, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Merge two videos (longer first), cut pauses > 1s, and burn Swedish TikTok subtitles."
    )
    parser.add_argument(
        "--burn-only",
        action="store_true",
        help="Skip trimming & transcription; rebuild ASS from edited subtitles_2.srt and re-burn.",
    )
    args = parser.parse_args()

    check_tools()

    if args.burn_only:
        if not MERGED_NO_SILENCE.exists() or not SRT_OUTPUT.exists():
            raise FileNotFoundError(
                "Run without --burn-only first so merged_trimmed_2.mp4 and subtitles_2.srt exist."
            )
        cues = parse_srt(SRT_OUTPUT)
        write_tiktok_ass(cues, ASS_OUTPUT)
        burn_ass_subtitles(MERGED_NO_SILENCE, ASS_OUTPUT, FINAL_OUTPUT)
        print(f"Re-burned edited subtitles into: {FINAL_OUTPUT.name}")
        return

    dur_a, fps_a = probe_video_info(VIDEO_A)
    dur_b, fps_b = probe_video_info(VIDEO_B)

    if VIDEO_A.name in TRIM_END_SEC:
        dur_a = min(dur_a, TRIM_END_SEC[VIDEO_A.name])
    if VIDEO_B.name in TRIM_END_SEC:
        dur_b = min(dur_b, TRIM_END_SEC[VIDEO_B.name])

    ordered = (
        [(VIDEO_A, dur_a), (VIDEO_B, dur_b)]
        if dur_a >= dur_b
        else [(VIDEO_B, dur_b), (VIDEO_A, dur_a)]
    )
    target_fps = fps_a if dur_a >= dur_b else fps_b
    print(
        f"Order (longer first): {ordered[0][0].name} ({ordered[0][1]:.1f}s) "
        f"-> {ordered[1][0].name} ({ordered[1][1]:.1f}s) @ {int(target_fps)} fps"
    )

    concat_trimmed_videos(ordered, MERGED_NO_SILENCE, target_fps=target_fps)
    print(f"Saved trimmed & merged video: {MERGED_NO_SILENCE.name}")

    cues = transcribe_swedish_cues(MERGED_NO_SILENCE, model_size=WHISPER_MODEL)
    write_srt(cues, SRT_OUTPUT)
    write_tiktok_ass(cues, ASS_OUTPUT)
    print(f"Generated {len(cues)} Swedish subtitle cues -> {SRT_OUTPUT.name}")

    burn_ass_subtitles(MERGED_NO_SILENCE, ASS_OUTPUT, FINAL_OUTPUT)
    print(f"Done! Final video saved to: {FINAL_OUTPUT.name}")


if __name__ == "__main__":
    main()