"""Shared paths, binary discovery, ffprobe helpers, and JSON utilities."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = Path(os.environ.get("CLIP_FACTORY_JOBS_DIR") or (PROJECT_ROOT / "jobs")).resolve()
CACHE_DIR = Path(os.environ.get("CLIP_FACTORY_CACHE_DIR") or (PROJECT_ROOT / ".cache")).resolve()
MODELS_DIR = CACHE_DIR / "models"
SECRETS_DIR = PROJECT_ROOT / "secrets"
PRESETS_FILE = PROJECT_ROOT / "presets" / "captions.json"

os.environ.setdefault("HF_HOME", str(CACHE_DIR / "hf"))
os.environ.setdefault("XDG_CACHE_HOME", str(CACHE_DIR / "xdg"))


def find_binary(name: str) -> Path:
    """Locate a required media binary (ffmpeg/ffprobe) or raise RuntimeError."""
    env_override = os.environ.get(f"{name.upper()}_PATH")
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate

    bundled_dir = PROJECT_ROOT / "tools" / "ffmpeg" / "bin"
    for candidate_name in (f"{name}.exe", name):
        candidate = bundled_dir / candidate_name
        if candidate.is_file():
            return candidate

    which_hit = shutil.which(name)
    if which_hit:
        return Path(which_hit)

    raise RuntimeError(
        f"Required binary '{name}' not found. Checked {name.upper()}_PATH, "
        f"{bundled_dir}, and PATH."
    )


def _parse_fps(rate_str: str | None) -> float:
    """Parse an ffprobe fractional frame rate string such as '30000/1001'."""
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            den = float(den_s)
            return float(num_s) / den if den else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def probe_media(path: Path | str) -> dict[str, Any]:
    """Probe a media file with ffprobe and return normalized stream metadata."""
    media_path = Path(path)
    if not media_path.exists():
        raise FileNotFoundError(f"Media file not found: {media_path}")

    ffprobe = find_binary("ffprobe")
    cmd = [
        str(ffprobe),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {media_path}: {proc.stderr.strip()}")

    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration_raw = fmt.get("duration") or (video_stream or {}).get("duration") or 0.0
    try:
        duration = float(duration_raw)
    except (TypeError, ValueError):
        duration = 0.0

    fps = 0.0
    if video_stream:
        fps = _parse_fps(video_stream.get("avg_frame_rate")) or _parse_fps(
            video_stream.get("r_frame_rate")
        )

    return {
        "duration": round(duration, 3),
        "width": int(video_stream.get("width", 0)) if video_stream else 0,
        "height": int(video_stream.get("height", 0)) if video_stream else 0,
        "fps": round(fps, 3),
        "has_audio": audio_stream is not None,
        "vcodec": video_stream.get("codec_name") if video_stream else None,
        "acodec": audio_stream.get("codec_name") if audio_stream else None,
    }


def slugify(text: str, max_len: int = 50) -> str:
    """Convert arbitrary text into an ASCII filename-safe slug."""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text.lower()).strip("-")
    if not cleaned:
        cleaned = "clip"
    return cleaned[:max_len].strip("-") or "clip"


def read_json(path: Path | str) -> Any:
    """Read UTF-8 JSON from disk."""
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path | str, data: Any) -> Path:
    """Write UTF-8 JSON to disk, creating parent directories if needed."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return out_path


def format_timestamp(seconds: float) -> str:
    """Format seconds into MM:SS or HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def load_caption_presets() -> dict[str, Any]:
    """Load caption style presets from presets/captions.json."""
    return read_json(PRESETS_FILE)


def decode_audio_ffmpeg(media_path: Path, sample_rate: int = 16000):
    """Decode audio stream to a mono float32 numpy array via bundled FFmpeg."""
    import numpy as np

    ffmpeg = find_binary("ffmpeg")
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg audio decode failed for {media_path}: {err}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()
