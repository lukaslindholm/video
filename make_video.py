import re
import subprocess
from pathlib import Path

SWEDISH_VIDEO = "video_2.mp4"   # 90.8s Swedish intro (comes first, silence-trimmed)
KOREAN_VIDEO = "video_1.mp4"    # 71.1s Korean outro (comes second, kept completely uncut)
OUTPUT_VIDEO = "final_tiktok.mp4"

SILENCE_THRESHOLD_DB = "-32dB"
MIN_SILENCE_DURATION = 1.0      # Cut pauses longer than 1.0s in Swedish video only
KEEP_PADDING = 0.15             # Keep 150ms breathing room around speech

# Timestamps (in seconds) aligned to speech in the unedited Swedish clip
SWEDISH_CUES = [
    (0.3, 9, "Okej. Ja, jag har sådär delvis lovat\ni en tidigare video att jag skulle försöka"),
    (9, 17, "göra en video så här, delvis på koreanska\nåtminstone en gång under det här utbytet."),
    (17, 20.5, "Och det börjar ju lida mot sitt slut nu,\noch jag har konstaterat här"),
    (20.5, 26.8, "att jag åtminstone inte kommer bli bättre\npå koreanska än vad jag är nu,"),
    (26.8, 31.5, "så det är now or never som det gäller\natt göra den här videon."),
    (31.5, 38.2, "Men det som jag också har konstaterat\när att det nog är mycket, mycket svårt."),
    (40.8, 48.5, "Men det som jag nu har gjort är det\natt istället för att använda AI"),
    (48.5, 55.2, "till att göra ett färdigt skript åt mig,\nså har jag försökt mitt bästa"),
    (55.2, 62.2, "att samla mina egna tankar och ord\ni någon sorts avskedshälsning kan man väl säga."),
    (62.2, 71.8, "Som också garanterat har mycket fel i sig\nom här nu mot förmodan"),
    (71.8, 76.2, "är någon koreansktalande\nsom kollar på det här."),
    (76.2, 82.8, "Så beklagar jag, men jag tycker\natt det viktigaste är"),
    (82.8, 87.8, "att det är liksom representativt\nav mina egna tankar och kunskaper."),
    (87.8, 90.6, "Så ja. Here you go."),
]

# Timestamps (in seconds) aligned to speech in the unedited Korean clip (kept uncut)
KOREAN_CUES = [
    (0.0, 8.2, "IShowSpeed은 정국어 이야기를 아주 좋아요.\n(IShowSpeed pratar kinesiska väldigt bra.)"),
    (8.2, 16.8, "그래서 저는 한국어 이야기를 하고 싶어요.\n(Därför vill jag prata på koreanska.)"),
    (16.8, 25.2, "저는 8월부터 한국어를 배워요.\n(Jag har lärt mig koreanska sedan augusti.)"),
    (25.2, 33.8, "하지만 한국어는 아주 힘들어요.\n(Men koreanska är väldigt svårt.)"),
    (33.8, 42.2, "다음 주에 시험 많아요. 재미없어요.\n(Nästa vecka har jag många prov. Det är tråkigt.)"),
    (42.2, 50.8, "저는 시험 후에 한국을 떠나요.\n(Efter proven lämnar jag Korea.)"),
    (50.8, 59.8, "한국은 재미있고 한국 사람은 친절해요.\n(Korea är roligt och koreaner är vänliga.)"),
    (59.8, 66.2, "저는 미래에 한국에 가고 싶어요.\n(Jag vill åka till Korea igen i framtiden.)"),
    (66.2, 71.0, "한국 감사합니다.\n(Tack, Korea.)"),
]


def get_duration(video_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", video_path
    ]
    return float(subprocess.check_output(cmd, text=True).strip())


def detect_keep_segments(video_path: str) -> list[tuple[float, float]]:
    duration = get_duration(video_path)
    cmd = [
        "ffmpeg", "-i", video_path,
        "-af", f"silencedetect=noise={SILENCE_THRESHOLD_DB}:d={MIN_SILENCE_DURATION}",
        "-f", "null", "-"
    ]
    proc = subprocess.run(cmd, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="ignore")

    starts = [float(m.group(1)) for m in re.finditer(r"silence_start:\s*([0-9.]+)", proc.stderr)]
    ends = [float(m.group(1)) for m in re.finditer(r"silence_end:\s*([0-9.]+)", proc.stderr)]

    if len(ends) < len(starts):
        ends.append(duration)

    silences = list(zip(starts, ends))
    keep = []
    cursor = 0.0

    for s_start, s_end in silences:
        seg_end = min(duration, s_start + KEEP_PADDING)
        if seg_end - cursor > 0.25:
            keep.append((cursor, seg_end))
        cursor = max(0.0, s_end - KEEP_PADDING)

    if duration - cursor > 0.25:
        keep.append((cursor, duration))

    return keep if keep else [(0.0, duration)]


def map_time(orig_t: float, segments: list[tuple[float, float]]) -> float:
    new_t = 0.0
    for seg_start, seg_end in segments:
        if orig_t <= seg_start:
            return new_t
        if orig_t <= seg_end:
            return new_t + (orig_t - seg_start)
        new_t += (seg_end - seg_start)
    return new_t


def remap_cues(cues: list[tuple[float, float, str]], segments: list[tuple[float, float]], offset: float):
    mapped = []
    for start, end, text in cues:
        new_start = map_time(start, segments) + offset
        new_end = map_time(end, segments) + offset
        if new_end - new_start > 0.35:
            mapped.append((new_start, new_end, text))
    return mapped


def format_srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    hrs, ms = divmod(ms, 3600000)
    mins, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def write_srt(cues: list[tuple[float, float, str]], srt_path: str):
    lines = []
    for idx, (start, end, text) in enumerate(cues, 1):
        lines.append(f"{idx}\n{format_srt_time(start)} --> {format_srt_time(end)}\n{text}\n")
    Path(srt_path).write_text("\n".join(lines), encoding="utf-8")


def trim_and_concat(sw_video: str, sw_segs: list, kr_video: str, kr_segs: list, merged_path: str):
    filter_parts = []
    concat_inputs = []
    idx = 0

    # Input 0: Swedish video (trimmed), Input 1: Korean video (uncut)
    for v_idx, segs in enumerate([sw_segs, kr_segs]):
        for s_start, s_end in segs:
            filter_parts.append(
                f"[{v_idx}:v]trim=start={s_start:.3f}:end={s_end:.3f},setpts=PTS-STARTPTS[v{idx}];"
                f"[{v_idx}:a]atrim=start={s_start:.3f}:end={s_end:.3f},asetpts=PTS-STARTPTS[a{idx}];"
            )
            concat_inputs.append(f"[v{idx}][a{idx}]")
            idx += 1

    filter_complex = "".join(filter_parts) + f"{''.join(concat_inputs)}concat=n={idx}:v=1:a=1[outv][outa]"
    cmd = [
        "ffmpeg", "-y", "-i", sw_video, "-i", kr_video,
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        merged_path
    ]
    subprocess.run(cmd, check=True)


def burn_subtitles(merged_path: str, srt_path: str, final_path: str):
    # TikTok-like styling: bold white text, crisp black outline, bottom-center safe margin
    style = (
        "FontName=Malgun Gothic,"
        "FontSize=14,"
        "Bold=1,"
        "PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,"
        "BackColour=&H64000000,"
        "BorderStyle=1,"
        "Outline=2.2,"
        "Shadow=0.8,"
        "Alignment=2,"
        "MarginV=42"
    )
    cmd = [
        "ffmpeg", "-y", "-i", merged_path,
        "-vf", f"subtitles={srt_path}:force_style='{style}'",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "copy",
        final_path
    ]
    subprocess.run(cmd, check=True)


def main():
    print("1/4 Detecting pauses > 1.0s in Swedish video (Korean video stays uncut)...")
    sw_segs = detect_keep_segments(SWEDISH_VIDEO)
    kr_duration = get_duration(KOREAN_VIDEO)
    kr_segs = [(0.0, kr_duration)]

    sw_trimmed_duration = sum(e - s for s, e in sw_segs)
    all_cues = (
        remap_cues(SWEDISH_CUES, sw_segs, offset=0.0)
        + remap_cues(KOREAN_CUES, kr_segs, offset=sw_trimmed_duration)
    )

    srt_file = "subtitles.srt"
    merged_file = "temp_merged.mp4"

    print("2/4 Generating synchronized .srt file...")
    write_srt(all_cues, srt_file)

    print("3/4 Trimming Swedish pauses and merging clips...")
    trim_and_concat(SWEDISH_VIDEO, sw_segs, KOREAN_VIDEO, kr_segs, merged_file)

    print("4/4 Burning TikTok-style subtitles...")
    burn_subtitles(merged_file, srt_file, OUTPUT_VIDEO)

    Path(merged_file).unlink(missing_ok=True)
    print(f"Done! Saved as {OUTPUT_VIDEO} (subtitles also saved in {srt_file}).")


if __name__ == "__main__":
    main()