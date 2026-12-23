import os
import sys
import json
import glob
import subprocess
from pathlib import Path
import whisper

OUTPUT_DIR = Path("output")
TEMP_DIR = Path("temp")
OUTPUT_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

CLIP_DURATION = 45  # segundos por clip
NUM_CLIPS = 3       # cuántos clips sacar por vídeo


def run(cmd):
    print(">", " ".join(cmd))
    subprocess.run(cmd, check=True)


def get_highlights_from_heatmap(url):
    """Intenta leer el heatmap ('Most Replayed') de YouTube sin descargar el vídeo."""
    try:
        res = subprocess.run(
            ["yt-dlp", "-j", "--skip-download", url],
            capture_output=True, text=True, check=True
        )
        info = json.loads(res.stdout)
        heatmap = info.get("heatmap") or []
        if not heatmap:
            return []

        sorted_blocks = sorted(heatmap, key=lambda x: x.get("value", 0), reverse=True)
        chosen = []
        for b in sorted_blocks:
            start = max(0, int(b["start_time"]) - 5)
            if all(abs(start - c) > CLIP_DURATION for c in chosen):
                chosen.append(start)
            if len(chosen) >= NUM_CLIPS:
                break
        return sorted(chosen)
    except Exception as e:
        print("No se pudo leer heatmap:", e)
        return []


def format_ts(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def download_segment(url, start_sec, duration, out_path):
    end_sec = start_sec + duration
    section = f"*{format_ts(start_sec)}-{format_ts(end_sec)}"
    run([
        "yt-dlp",
        "--download-sections", section,
        "--force-keyframes-at-cuts",
        "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        url
    ])


def make_srt(audio_or_video_path, srt_path, model):
    result = model.transcribe(str(audio_or_video_path), fp16=False)

    def srt_time(t):
        h = int(t // 3600)
        m = int((t % 3600) // 60)
        s = int(t % 60)
        ms = int((t - int(t)) * 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    with open(srt_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(result["segments"], start=1):
            f.write(f"{i}\n{srt_time(seg['start'])} --> {srt_time(seg['end'])}\n{seg['text'].strip()}\n\n")


def render_vertical(in_path, srt_path, out_path):
    style = "FontName=Arial,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=120"
    vf = f"scale=-1:1920,crop=1080:1920,subtitles={srt_path}:force_style='{style}'"
    run([
        "ffmpeg", "-y",
        "-i", str(in_path),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        str(out_path)
    ])


def main():
    if len(sys.argv) < 2:
        print("Uso: python auto_clip.py <URL>")
        sys.exit(1)

    url = sys.argv[1].strip()
    print(f"Procesando: {url}")

    starts = get_highlights_from_heatmap(url)
    if not starts:
        print("Sin heatmap disponible; usando puntos fijos de respaldo.")
        starts = [120, 480, 900][:NUM_CLIPS]

    print("Timestamps seleccionados (seg):", starts)
    model = whisper.load_model("tiny")

    for idx, start in enumerate(starts, start=1):
        raw_path = TEMP_DIR / f"raw_{idx}.mp4"
        srt_path = TEMP_DIR / f"clip_{idx}.srt"
        final_path = OUTPUT_DIR / f"clip_{idx}.mp4"

        download_segment(url, start, CLIP_DURATION, raw_path)
        make_srt(raw_path, srt_path, model)
        render_vertical(raw_path, srt_path, final_path)
        print(f"Clip listo: {final_path}")

    for f in glob.glob(str(TEMP_DIR / "*")):
        os.remove(f)


if __name__ == "__main__":
    main()
