"""Stage 2b: Targeted clip cutting and word-level Whisper transcription."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from pipeline.common import (
    MODELS_DIR,
    decode_audio_ffmpeg,
    find_binary,
    probe_media,
    read_json,
    write_json,
)


def _cut_local(ffmpeg: Path, src: Path, out_mp4: Path, start: float, duration: float) -> None:
    cmd = [
        str(ffmpeg),
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(src),
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "18",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg cut failed for {out_mp4.name}: {proc.stderr.strip()}")


def _cut_remote(
    ffmpeg: Path, url: str, out_mp4: Path, start: float, end: float, raw_dir: Path, clip_id: str
) -> None:
    pad_start = max(0.0, start - 1.5)
    pad_end = end + 1.5
    trim_offset = start - pad_start
    duration = max(0.5, end - start)

    tmp_template = raw_dir / f"_{clip_id}_tmp.%(ext)s"
    for old_tmp in raw_dir.glob(f"_{clip_id}_tmp.*"):
        old_tmp.unlink(missing_ok=True)

    ydl_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--quiet",
        "--no-warnings",
        "--no-playlist",
        "--ffmpeg-location",
        str(ffmpeg.parent),
        "--download-sections",
        f"*{pad_start:.3f}-{pad_end:.3f}",
        "--force-keyframes-at-cuts",
        "-f",
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        str(tmp_template),
        url,
    ]
    proc = subprocess.run(ydl_cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"yt-dlp section download failed for {clip_id}: {proc.stderr.strip()}")

    downloaded = sorted(raw_dir.glob(f"_{clip_id}_tmp.*"))
    if not downloaded:
        raise RuntimeError(f"yt-dlp did not create a file for {clip_id}")

    tmp_file = downloaded[0]
    try:
        _cut_local(ffmpeg, tmp_file, out_mp4, trim_offset, duration)
    finally:
        for leftover in raw_dir.glob(f"_{clip_id}_tmp.*"):
            leftover.unlink(missing_ok=True)


def _transcribe_words(model: Any, clip_mp4: Path, clip_id: str) -> dict[str, Any]:
    audio = decode_audio_ffmpeg(clip_mp4, sample_rate=16000)
    segments, info = model.transcribe(
        audio,
        word_timestamps=True,
        vad_filter=True,
    )
    words: list[dict[str, Any]] = []
    for seg in segments:
        for w in getattr(seg, "words", None) or []:
            token = (w.word or "").strip()
            if not token:
                continue
            start = round(float(w.start), 3)
            end = round(max(float(w.end), start + 0.05), 3)
            words.append({"start": start, "end": end, "word": token})

    probe = probe_media(clip_mp4)
    return {
        "clip_id": clip_id,
        "language": getattr(info, "language", None),
        "duration": probe["duration"],
        "words": words,
    }


def run_cut_and_transcribe(
    job_dir: Path,
    plan_path: Path,
    whisper_model_name: str,
    clip_ids: set[str] | None,
    skip_whisper: bool,
) -> dict[str, Any]:
    metadata = read_json(job_dir / "metadata.json")
    plan = read_json(plan_path)
    clips = plan.get("clips") or []
    if clip_ids:
        clips = [c for c in clips if c.get("id") in clip_ids]
    if not clips:
        raise ValueError("No matching clips found in plan.json.")

    ffmpeg = find_binary("ffmpeg")
    raw_dir = job_dir / "clips" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    whisper_model = None
    results: list[dict[str, Any]] = []

    for clip in clips:
        clip_id = str(clip["id"])
        start = float(clip["start"])
        end = float(clip["end"])
        duration = max(0.5, end - start)
        out_mp4 = raw_dir / f"{clip_id}.mp4"

        if metadata.get("source_type") == "local":
            _cut_local(ffmpeg, Path(metadata["source"]), out_mp4, start, duration)
        else:
            _cut_remote(ffmpeg, metadata["source"], out_mp4, start, end, raw_dir, clip_id)

        probe = probe_media(out_mp4)
        words_path = raw_dir / f"{clip_id}_words.json"
        word_count = 0

        if not skip_whisper and probe["has_audio"]:
            if whisper_model is None:
                from faster_whisper import WhisperModel

                MODELS_DIR.mkdir(parents=True, exist_ok=True)
                whisper_model = WhisperModel(
                    whisper_model_name,
                    device="cpu",
                    compute_type="int8",
                    download_root=str(MODELS_DIR),
                )
            words_payload = _transcribe_words(whisper_model, out_mp4, clip_id)
            write_json(words_path, words_payload)
            word_count = len(words_payload["words"])

        results.append(
            {
                "clip_id": clip_id,
                "raw_video": f"clips/raw/{clip_id}.mp4",
                "duration": probe["duration"],
                "words_file": f"clips/raw/{clip_id}_words.json" if words_path.exists() else None,
                "word_count": word_count,
            }
        )

    return {"job_dir": str(job_dir), "clips": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cut target clips and transcribe word timestamps.")
    parser.add_argument("--job-dir", required=True, help="Path to job directory.")
    parser.add_argument("--plan", default=None, help="Path to plan.json (defaults to <job-dir>/plan.json).")
    parser.add_argument("--whisper-model", default="small", help="faster-whisper model for word timestamps.")
    parser.add_argument("--clip-ids", default=None, help="Comma-separated clip IDs to process.")
    parser.add_argument("--skip-whisper", action="store_true", help="Skip word-level transcription.")
    args = parser.parse_args(argv)

    job_dir = Path(args.job_dir).resolve()
    plan_path = Path(args.plan).resolve() if args.plan else (job_dir / "plan.json")
    clip_ids = (
        {cid.strip() for cid in args.clip_ids.split(",") if cid.strip()}
        if args.clip_ids
        else None
    )

    summary = run_cut_and_transcribe(
        job_dir=job_dir,
        plan_path=plan_path,
        whisper_model_name=args.whisper_model,
        clip_ids=clip_ids,
        skip_whisper=args.skip_whisper,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
