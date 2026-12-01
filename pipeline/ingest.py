"""Stage 1: Audio/transcript-first ingest for URLs and local video files."""

from __future__ import annotations

import argparse
import html
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import yt_dlp

from pipeline.common import (
    JOBS_DIR,
    MODELS_DIR,
    decode_audio_ffmpeg,
    find_binary,
    format_timestamp,
    probe_media,
    slugify,
    write_json,
)

VTT_TIMESTAMP_RE = re.compile(
    r"(?:(?P<h1>\d{1,2}):)?(?P<m1>\d{2}):(?P<s1>\d{2}[.,]\d{3})\s*-->\s*"
    r"(?:(?P<h2>\d{1,2}):)?(?P<m2>\d{2}):(?P<s2>\d{2}[.,]\d{3})"
)
CUE_TAG_RE = re.compile(r"<[^>]+>")


def _parse_ts(h: str | None, m: str, s: str) -> float:
    hours = int(h) if h else 0
    minutes = int(m)
    seconds = float(s.replace(",", "."))
    return round(hours * 3600 + minutes * 60 + seconds, 3)


def _clean_caption_text(lines: list[str]) -> str:
    joined = " ".join(line.strip() for line in lines if line.strip())
    no_tags = CUE_TAG_RE.sub("", joined)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def parse_subtitle_file(path: Path) -> list[dict[str, Any]]:
    """Parse VTT or SRT cues and deduplicate YouTube rolling-caption repeats."""
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r"\r?\n\r?\n+", raw_text.strip())
    segments: list[dict[str, Any]] = []
    last_lines: list[str] = []

    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        if lines[0].startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue

        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ts_idx is None:
            continue

        match = VTT_TIMESTAMP_RE.search(lines[ts_idx])
        if not match:
            continue

        start = _parse_ts(match.group("h1"), match.group("m1"), match.group("s1"))
        end = _parse_ts(match.group("h2"), match.group("m2"), match.group("s2"))
        if end <= start:
            continue

        cue_lines = [
            _clean_caption_text([ln]) for ln in lines[ts_idx + 1 :] if _clean_caption_text([ln])
        ]
        if not cue_lines:
            continue

        # YouTube auto-captions repeat the previous cue's line before adding a new line.
        if last_lines and cue_lines == last_lines:
            continue
        new_lines = [ln for ln in cue_lines if ln not in last_lines]
        last_lines = cue_lines

        text = _clean_caption_text(new_lines or cue_lines)
        if not text:
            continue

        if segments and segments[-1]["text"] == text:
            segments[-1]["end"] = max(segments[-1]["end"], end)
        elif segments and start < segments[-1]["end"] and text.startswith(segments[-1]["text"]):
            segments[-1]["text"] = text
            segments[-1]["end"] = max(segments[-1]["end"], end)
        else:
            segments.append({"start": start, "end": end, "text": text})

    return segments


def _transcribe_audio_whisper(
    media_path: Path, model_name: str, langs: list[str]
) -> tuple[list[dict[str, Any]], str | None]:
    from faster_whisper import WhisperModel

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    model = WhisperModel(
        model_name,
        device="cpu",
        compute_type="int8",
        download_root=str(MODELS_DIR),
    )
    lang_hint = langs[0] if len(langs) == 1 else None
    audio = decode_audio_ffmpeg(media_path, sample_rate=16000)
    raw_segments, info = model.transcribe(
        audio,
        language=lang_hint,
        vad_filter=True,
    )
    segments = [
        {
            "start": round(float(seg.start), 3),
            "end": round(float(seg.end), 3),
            "text": seg.text.strip(),
        }
        for seg in raw_segments
        if seg.text and seg.text.strip()
    ]
    return segments, getattr(info, "language", None)


def _pick_light_stream_url(info: dict[str, Any]) -> str | None:
    formats = info.get("formats") or []
    video_formats = [
        fmt
        for fmt in formats
        if fmt.get("url")
        and fmt.get("vcodec") not in (None, "none")
        and (fmt.get("height") or 9999) <= 480
        and fmt.get("protocol") not in ("mhtml",)
    ]
    if video_formats:
        video_formats.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return video_formats[0]["url"]

    any_video = [
        fmt
        for fmt in formats
        if fmt.get("url")
        and fmt.get("vcodec") not in (None, "none")
        and fmt.get("protocol") not in ("mhtml",)
    ]
    if any_video:
        any_video.sort(key=lambda f: (f.get("height") or 9999, f.get("tbr") or 9999))
        return any_video[0]["url"]

    return info.get("url")


def _extract_sample_frames(
    source_input: str,
    duration: float,
    frames_dir: Path,
    count: int,
    thumbnail_url: str | None = None,
) -> list[str]:
    ffmpeg = find_binary("ffmpeg")
    frames_dir.mkdir(parents=True, exist_ok=True)
    n = max(1, count)
    safe_dur = max(1.0, duration)
    saved: list[str] = []

    for idx in range(n):
        frac = 0.5 if n == 1 else (0.08 + 0.84 * idx / (n - 1))
        ts = round(safe_dur * frac, 3)
        out_jpg = frames_dir / f"frame_{idx + 1:02d}.jpg"
        cmd = [
            str(ffmpeg),
            "-y",
            "-ss",
            f"{ts:.3f}",
            "-i",
            source_input,
            "-frames:v",
            "1",
            "-vf",
            "scale=960:-2",
            "-q:v",
            "4",
            str(out_jpg),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0:
            saved.append(f"sample_frames/{out_jpg.name}")

    if not saved and thumbnail_url:
        thumb_path = frames_dir / "frame_01_thumb.jpg"
        try:
            urllib.request.urlretrieve(thumbnail_url, thumb_path)
            if thumb_path.is_file() and thumb_path.stat().st_size > 0:
                saved.append(f"sample_frames/{thumb_path.name}")
        except OSError:
            pass

    return saved


def _select_best_sub_file(subs_dir: Path, langs: list[str]) -> tuple[Path | None, str | None]:
    candidates = sorted(subs_dir.glob("*.vtt")) + sorted(subs_dir.glob("*.srt"))
    if not candidates:
        return None, None
    for lang in langs:
        for cand in candidates:
            if f".{lang}." in cand.name or cand.stem.endswith(f".{lang}"):
                return cand, lang
    return candidates[0], None


def _write_transcript_outputs(
    job_dir: Path,
    segments: list[dict[str, Any]],
    transcript_source: str,
    language: str | None,
) -> None:
    write_json(
        job_dir / "transcript.json",
        {
            "job_id": job_dir.name,
            "source": transcript_source,
            "language": language,
            "segments": segments,
        },
    )
    lines = [
        f"[{format_timestamp(seg['start'])} - {format_timestamp(seg['end'])}] {seg['text']}"
        for seg in segments
    ]
    (job_dir / "transcript.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def ingest_url(
    url: str,
    jobs_dir: Path,
    job_id: str | None,
    langs: list[str],
    whisper_model: str,
    frames: int,
    skip_whisper: bool,
) -> dict[str, Any]:
    ffmpeg_bin_dir = find_binary("ffmpeg").parent

    probe_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ffmpeg_location": str(ffmpeg_bin_dir),
    }
    with yt_dlp.YoutubeDL(probe_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    resolved_id = job_id or slugify(str(info.get("id") or info.get("title") or "video"), max_len=40)
    job_dir = jobs_dir / resolved_id
    subs_dir = job_dir / "subs"
    subs_dir.mkdir(parents=True, exist_ok=True)

    sub_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": langs,
        "subtitlesformat": "vtt/srt/best",
        "outtmpl": str(subs_dir / "source.%(ext)s"),
        "ffmpeg_location": str(ffmpeg_bin_dir),
    }
    try:
        with yt_dlp.YoutubeDL(sub_opts) as ydl:
            ydl.download([url])
    except Exception:
        pass

    segments: list[dict[str, Any]] = []
    transcript_source = "none"
    detected_lang: str | None = None

    sub_file, sub_lang = _select_best_sub_file(subs_dir, langs)
    if sub_file:
        segments = parse_subtitle_file(sub_file)
        if segments:
            transcript_source = "subtitles"
            detected_lang = sub_lang

    if not segments and not skip_whisper:
        audio_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "bestaudio/best",
            "outtmpl": str(job_dir / "audio.%(ext)s"),
            "ffmpeg_location": str(ffmpeg_bin_dir),
        }
        with yt_dlp.YoutubeDL(audio_opts) as ydl:
            ydl.download([url])
        audio_files = sorted(job_dir.glob("audio.*"))
        if audio_files:
            segments, detected_lang = _transcribe_audio_whisper(audio_files[0], whisper_model, langs)
            transcript_source = f"whisper:{whisper_model}"
    elif not segments and skip_whisper:
        transcript_source = "skipped"

    duration = float(info.get("duration") or 0.0)
    stream_url = _pick_light_stream_url(info)
    sample_frames: list[str] = []
    if stream_url:
        sample_frames = _extract_sample_frames(
            stream_url, duration, job_dir / "sample_frames", frames, info.get("thumbnail")
        )
    elif info.get("thumbnail"):
        sample_frames = _extract_sample_frames(
            info["thumbnail"], 1.0, job_dir / "sample_frames", 1, info.get("thumbnail")
        )

    metadata = {
        "job_id": resolved_id,
        "source": info.get("webpage_url") or url,
        "source_type": "url",
        "video_id": info.get("id"),
        "title": info.get("title") or resolved_id,
        "channel": info.get("channel") or info.get("uploader"),
        "duration": round(duration, 3),
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "fps": round(float(info.get("fps") or 0.0), 3),
        "has_audio": True,
        "transcript_source": transcript_source,
        "language": detected_lang,
        "sample_frames": sample_frames,
    }
    write_json(job_dir / "metadata.json", metadata)
    _write_transcript_outputs(job_dir, segments, transcript_source, detected_lang)
    return {
        "job_dir": str(job_dir),
        "metadata": metadata,
        "segment_count": len(segments),
    }


def ingest_local(
    source_path: Path,
    jobs_dir: Path,
    job_id: str | None,
    langs: list[str],
    whisper_model: str,
    frames: int,
    skip_whisper: bool,
) -> dict[str, Any]:
    src = source_path.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Local video file not found: {src}")

    probe = probe_media(src)
    resolved_id = job_id or slugify(src.stem, max_len=40)
    job_dir = jobs_dir / resolved_id
    job_dir.mkdir(parents=True, exist_ok=True)

    segments: list[dict[str, Any]] = []
    transcript_source = "none"
    detected_lang: str | None = None

    sidecar_subs = list(src.parent.glob(f"{src.stem}*.vtt")) + list(src.parent.glob(f"{src.stem}*.srt"))
    for sub in sorted(sidecar_subs):
        segments = parse_subtitle_file(sub)
        if segments:
            transcript_source = "sidecar_subtitles"
            break

    if not segments and not skip_whisper and probe["has_audio"]:
        segments, detected_lang = _transcribe_audio_whisper(src, whisper_model, langs)
        transcript_source = f"whisper:{whisper_model}"
    elif not segments and skip_whisper:
        transcript_source = "skipped"

    sample_frames = _extract_sample_frames(
        str(src), probe["duration"], job_dir / "sample_frames", frames
    )

    metadata = {
        "job_id": resolved_id,
        "source": str(src),
        "source_type": "local",
        "video_id": None,
        "title": src.stem,
        "channel": None,
        "duration": probe["duration"],
        "width": probe["width"],
        "height": probe["height"],
        "fps": probe["fps"],
        "has_audio": probe["has_audio"],
        "transcript_source": transcript_source,
        "language": detected_lang,
        "sample_frames": sample_frames,
    }
    write_json(job_dir / "metadata.json", metadata)
    _write_transcript_outputs(job_dir, segments, transcript_source, detected_lang)
    return {
        "job_dir": str(job_dir),
        "metadata": metadata,
        "segment_count": len(segments),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audio/transcript-first video ingest.")
    parser.add_argument("source", help="Remote video URL or local video file path.")
    parser.add_argument("--job-id", default=None, help="Explicit job directory name.")
    parser.add_argument("--jobs-dir", default=str(JOBS_DIR), help="Root directory for jobs.")
    parser.add_argument("--langs", default="de,en", help="Comma-separated subtitle language priority.")
    parser.add_argument("--whisper-model", default="base", help="Fallback faster-whisper model.")
    parser.add_argument("--frames", type=int, default=6, help="Number of sample frames to extract.")
    parser.add_argument("--skip-whisper", action="store_true", help="Skip Whisper if no subtitles found.")
    args = parser.parse_args(argv)

    langs = [item.strip() for item in args.langs.split(",") if item.strip()] or ["de", "en"]
    jobs_dir = Path(args.jobs_dir).resolve()

    if args.source.startswith(("http://", "https://")):
        result = ingest_url(
            args.source,
            jobs_dir=jobs_dir,
            job_id=args.job_id,
            langs=langs,
            whisper_model=args.whisper_model,
            frames=args.frames,
            skip_whisper=args.skip_whisper,
        )
    else:
        result = ingest_local(
            Path(args.source),
            jobs_dir=jobs_dir,
            job_id=args.job_id,
            langs=langs,
            whisper_model=args.whisper_model,
            frames=args.frames,
            skip_whisper=args.skip_whisper,
        )

    import json

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
