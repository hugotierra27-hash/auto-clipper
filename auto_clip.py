import os
import sys
import json
import glob
import random
import subprocess
from pathlib import Path
import whisper

OUTPUT_DIR = Path("output")
TEMP_DIR = Path("temp")
COOKIES_PATH = Path("cookies.txt")
OUTPUT_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

CLIP_DURATION = 30  # segundos por clip
NUM_CLIPS = 6       # cuántos clips sacar por vídeo

# Tu nuevo vídeo de retención visual (mitad inferior)
DEFAULT_GAMEPLAY_URL = "https://www.youtube.com/watch?v=XBIaqOm0RKQ"


def run(cmd):
    print(">", " ".join(cmd))
    subprocess.run(cmd, check=True)


def ytdlp_base_args():
    args = ["--remote-components", "ejs:github"]
    if COOKIES_PATH.exists():
        args.extend(["--cookies", str(COOKIES_PATH)])
    return args


def get_video_info(url):
    res = subprocess.run(
        ["yt-dlp", *ytdlp_base_args(), "-j", "--skip-download", url],
        capture_output=True, text=True, check=True
    )
    return json.loads(res.stdout)


def get_highlights_from_heatmap(info):
    heatmap = info.get("heatmap") or []
    if not heatmap:
        return []

    sorted_blocks = sorted(heatmap, key=lambda x: x.get("value", 0), reverse=True)
    chosen = []
    for b in sorted_blocks:
        start = max(0, int(b["start_time"]) - 3)
        if all(abs(start - c) > CLIP_DURATION for c in chosen):
            chosen.append(start)
        if len(chosen) >= NUM_CLIPS:
            break
    return sorted(chosen)


def format_ts(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def download_segment(url, start_sec, duration, out_path, video_only=False):
    end_sec = start_sec + duration
    section = f"*{format_ts(start_sec)}-{format_ts(end_sec)}"
    fmt = "bestvideo[height<=1080][ext=mp4]/best[height<=1080]/best" if video_only else "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
    run([
        "yt-dlp",
        *ytdlp_base_args(),
        "--download-sections", section,
        "-f", fmt,
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        url
    ])


def ass_time(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    cs = int(round((t - int(t)) * 100))
    if cs == 100:
        cs = 99
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def make_word_by_word_ass(video_path, ass_path, model):
    result = model.transcribe(str(video_path), fp16=False, word_timestamps=True)

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,110,&H0000FFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,8,3,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    lines = []
    for seg in result.get("segments", []):
        for w in seg.get("words", []):
            text = w.get("word", "").strip()
            if not text:
                continue
            start = w["start"]
            end = max(w["end"], start + 0.08)
            lines.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{text.upper()}"
            )

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(lines) + "\n")


def render_split_screen(top_path, bottom_path, ass_path, out_path):
    filter_complex = (
        "[0:v]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,setsar=1[top];"
        "[1:v]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,setsar=1[bottom];"
        f"[top][bottom]vstack=inputs=2,ass={ass_path}[v]"
    )
    run([
        "ffmpeg", "-y",
        "-i", str(top_path),
        "-i", str(bottom_path),
        "-filter_complex", filter_complex,
        "-map", "[v]",
        "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        str(out_path)
    ])


def main():
    if len(sys.argv) < 2:
        print("Uso: python auto_clip.py <URL_PODCAST> [URL_GAMEPLAY]")
        sys.exit(1)

    podcast_url = sys.argv[1].strip()
    gameplay_url = sys.argv[2].strip() if len(sys.argv) >= 3 and sys.argv[2].strip() else DEFAULT_GAMEPLAY_URL

    print(f"Video principal (arriba): {podcast_url}")
    print(f"Gameplay fondo (abajo):   {gameplay_url}")

    try:
        top_info = get_video_info(podcast_url)
        starts = get_highlights_from_heatmap(top_info)
    except Exception as e:
        print("Error leyendo info del pódcast:", e)
        starts = []

    if not starts:
        print("Sin heatmap disponible; usando puntos fijos de respaldo.")
        starts = [120, 420, 720, 1020, 1320, 1620][:NUM_CLIPS]

    try:
        gp_info = get_video_info(gameplay_url)
        gp_duration = int(gp_info.get("duration") or 600)
    except Exception as e:
        print("Error leyendo duración del gameplay:", e)
        gp_duration = 600

    max_gp_start = max(10, gp_duration - CLIP_DURATION - 10)
    print("Timestamps del pódcast (seg):", starts)

    model = whisper.load_model("tiny")

    for idx, start in enumerate(starts, start=1):
        top_path = TEMP_DIR / f"top_{idx}.mp4"
        bottom_path = TEMP_DIR / f"bottom_{idx}.mp4"
        ass_path = TEMP_DIR / f"clip_{idx}.ass"
        final_path = OUTPUT_DIR / f"clip_{idx}.mp4"

        gp_start = random.randint(10, max_gp_start)

        download_segment(podcast_url, start, CLIP_DURATION, top_path, video_only=False)
        download_segment(gameplay_url, gp_start, CLIP_DURATION, bottom_path, video_only=True)
        make_word_by_word_ass(top_path, ass_path, model)
        render_split_screen(top_path, bottom_path, ass_path, final_path)
        print(f"Clip listo: {final_path}")

    for f in glob.glob(str(TEMP_DIR / "*")):
        os.remove(f)


if __name__ == "__main__":
    main()
