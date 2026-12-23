import os
import sys
import json
import glob
import re
import random
import subprocess
import urllib.request
import urllib.parse
from pathlib import Path
import whisper

OUTPUT_DIR = Path("output")
TEMP_DIR = Path("temp")
COOKIES_PATH = Path("cookies.txt")
OUTPUT_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

CLIP_DURATION = 30  # segundos por clip
NUM_CLIPS = 6       # cuántos clips sacar por vídeo
SKIP_INTRO_OUTRO_SEC = 90  # evita los primeros y últimos 90s (donde suelen caer anuncios)

# Tu nuevo vídeo de retención visual (mitad inferior)
DEFAULT_GAMEPLAY_URL = "https://www.youtube.com/watch?v=XBIaqOm0RKQ"

# Palabras y frases típicas de lecturas de patrocinadores (respaldo si aún no está en SponsorBlock)
AD_KEYWORDS = [
    r"\buse code\b",
    r"\bpromo code\b",
    r"\bsponsored by\b",
    r"\bbrought to you by\b",
    r"\blink in the description\b",
    r"\blink below\b",
    r"\bpercent off\b",
    r"\b%\s*off\b",
    r"\bfirst order\b",
    r"\bfree shipping\b",
    r"\bmoney back guarantee\b",
    r"\btoday'?s sponsor\b",
    r"\bbetterhelp\b",
    r"\bbluechew\b",
    r"\bdraftkings\b",
    r"\bprizepicks\b",
    r"\bag1\b",
    r"\brocket money\b",
    r"\bmanscaped\b",
    r"\bnordvpn\b",
    r"\bexpressvpn\b",
    r"\bhello ?fresh\b",
    r"\bfactor\b",
]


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


def extract_video_id(url: str):
    patterns = [
        r"v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"shorts/([A-Za-z0-9_-]{11})",
        r"embed/([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def get_sponsor_segments(video_url: str):
    video_id = extract_video_id(video_url)
    if not video_id:
        return []

    categories = urllib.parse.quote('["sponsor","selfpromo","interaction"]')
    api_url = f"https://sponsor.ajay.app/api/skipSegments?videoID={urllib.parse.quote(video_id)}&categories={categories}"
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "auto-clipper/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        segments = [(float(item["segment"][0]), float(item["segment"][1])) for item in data]
        print(f"[SponsorBlock] {len(segments)} segmentos de anuncio detectados.")
        return segments
    except Exception as e:
        print(f"[SponsorBlock] Sin datos para este vídeo ({e}).")
        return []


def overlaps_sponsor(start: float, duration: float, sponsor_segments) -> bool:
    end = start + duration
    for s_start, s_end in sponsor_segments:
        if start < s_end and end > s_start:
            return True
    return False


def is_ad_transcript(text: str) -> bool:
    lower = text.lower()
    hits = [kw for kw in AD_KEYWORDS if re.search(kw, lower)]
    if hits:
        print(f"[AdFilter] Clip descartado por anuncio (coincidencias: {hits}).")
        return True
    return False


def get_candidates_from_heatmap(info, sponsor_segments):
    """Devuelve candidatos limpios (ordenados de mayor a menor retención) para tener reservas si alguno resulta ser anuncio."""
    heatmap = info.get("heatmap") or []
    duration = int(info.get("duration") or 0)
    if not heatmap:
        return []

    sorted_blocks = sorted(heatmap, key=lambda x: x.get("value", 0), reverse=True)
    chosen = []
    # Guardamos hasta NUM_CLIPS * 3 candidatos de respaldo
    max_candidates = NUM_CLIPS * 3

    for b in sorted_blocks:
        start = max(0, int(b["start_time"]) - 3)

        # Saltar primeros y últimos 90 segundos si el vídeo es lo bastante largo
        if duration > (SKIP_INTRO_OUTRO_SEC * 2 + CLIP_DURATION):
            if start < SKIP_INTRO_OUTRO_SEC or (start + CLIP_DURATION) > (duration - SKIP_INTRO_OUTRO_SEC):
                continue

        # Saltar cualquier tramo que pise un anuncio de SponsorBlock
        if overlaps_sponsor(start, CLIP_DURATION, sponsor_segments):
            continue

        if all(abs(start - c) > CLIP_DURATION for c in chosen):
            chosen.append(start)
        if len(chosen) >= max_candidates:
            break

    return chosen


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
    full_text = " ".join(seg.get("text", "") for seg in result.get("segments", []))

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

    return full_text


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

    sponsor_segments = get_sponsor_segments(podcast_url)

    try:
        top_info = get_video_info(podcast_url)
        candidates = get_candidates_from_heatmap(top_info, sponsor_segments)
    except Exception as e:
        print("Error leyendo info del pódcast:", e)
        candidates = []

    if not candidates:
        print("Sin heatmap limpio disponible; usando puntos fijos de respaldo.")
        fallback_points = [180, 480, 780, 1080, 1380, 1680, 1980, 2280, 2580, 2880]
        candidates = [s for s in fallback_points if not overlaps_sponsor(s, CLIP_DURATION, sponsor_segments)]

    try:
        gp_info = get_video_info(gameplay_url)
        gp_duration = int(gp_info.get("duration") or 600)
    except Exception as e:
        print("Error leyendo duración del gameplay:", e)
        gp_duration = 600

    max_gp_start = max(10, gp_duration - CLIP_DURATION - 10)
    print("Candidatos del pódcast (seg):", candidates)

    model = whisper.load_model("tiny")

    saved_count = 0
    for start in candidates:
        if saved_count >= NUM_CLIPS:
            break

        next_idx = saved_count + 1
        top_path = TEMP_DIR / f"top_try_{start}.mp4"
        bottom_path = TEMP_DIR / f"bottom_try_{start}.mp4"
        ass_path = TEMP_DIR / f"clip_try_{start}.ass"
        final_path = OUTPUT_DIR / f"clip_{next_idx}.mp4"

        print(f"\n--- Probando candidato en {format_ts(start)} (para clip_{next_idx}.mp4) ---")
        download_segment(podcast_url, start, CLIP_DURATION, top_path, video_only=False)
        full_text = make_word_by_word_ass(top_path, ass_path, model)

        if is_ad_transcript(full_text):
            print(f"Saltando candidato {format_ts(start)} por detectar publicidad en el audio.")
            for p in (top_path, ass_path):
                if p.exists():
                    p.unlink()
            continue

        gp_start = random.randint(10, max_gp_start)
        download_segment(gameplay_url, gp_start, CLIP_DURATION, bottom_path, video_only=True)
        render_split_screen(top_path, bottom_path, ass_path, final_path)

        saved_count += 1
        print(f"Clip listo ({saved_count}/{NUM_CLIPS}): {final_path}")

    for f in glob.glob(str(TEMP_DIR / "*")):
        os.remove(f)


if __name__ == "__main__":
    main()
