"""Render vertical 9:16 clips with layout reframing, burned-in ASS captions, and loudnorm."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from pipeline.captions import build_ass_from_words
from pipeline.common import find_binary, probe_media, read_json
from pipeline.face_track import compute_face_track_crop_expr, detect_webcam_box
from pipeline.user_prefs import get_default_caption_preset

VALID_LAYOUTS = ("face_track", "split_screen", "blur_bg", "center_crop")


def _even(n: float | int, minimum: int = 2) -> int:
    val = int(round(n))
    val = val - (val % 2)
    return max(minimum, val)


def _cover_crop_box(
    box_x: int, box_y: int, box_w: int, box_h: int, target_w: int, target_h: int
) -> tuple[int, int, int, int]:
    """Compute a centered even-sized crop inside (box_x, box_y, box_w, box_h) matching target aspect."""
    target_ar = target_w / target_h
    box_ar = box_w / max(1, box_h)

    if box_ar > target_ar:
        ch = _even(box_h)
        cw = min(_even(box_w), _even(ch * target_ar))
    else:
        cw = _even(box_w)
        ch = min(_even(box_h), _even(cw / target_ar))

    cx = box_x + max(0, (box_w - cw) // 2)
    cy = box_y + max(0, (box_h - ch) // 2)
    return cw, ch, cx, cy


def _build_layout_filter(
    layout: str,
    raw_mp4: Path,
    src_w: int,
    src_h: int,
    cam_box: list[float] | None,
) -> tuple[str, bool]:
    """Return (filter_expr, uses_filter_complex)."""
    if layout == "center_crop":
        cw, ch, cx, cy = _cover_crop_box(0, 0, src_w, src_h, 1080, 1920)
        return f"crop=w={cw}:h={ch}:x={cx}:y={cy},scale=1080:1920:flags=lanczos,setsar=1", False

    if layout == "face_track":
        cw, ch, _, cy = _cover_crop_box(0, 0, src_w, src_h, 1080, 1920)
        x_expr = compute_face_track_crop_expr(raw_mp4, src_w, src_h, cw)
        return (
            f"crop=w={cw}:h={ch}:x='{x_expr}':y={cy},scale=1080:1920:flags=lanczos,setsar=1",
            False,
        )

    if layout == "blur_bg":
        cw, ch, cx, cy = _cover_crop_box(0, 0, src_w, src_h, 1080, 1920)
        fg_chain = (
            "[0:v]split=2[bg][fg];"
            f"[bg]crop=w={cw}:h={ch}:x={cx}:y={cy},scale=1080:1920:flags=bilinear,"
            "gblur=sigma=28,eq=brightness=-0.08[bgf];"
            "[fg]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos[fgf];"
            "[bgf][fgf]overlay=(W-w)/2:(H-h)/2,setsar=1"
        )
        return fg_chain, True

    if layout == "split_screen":
        box = cam_box or detect_webcam_box(raw_mp4)
        bx = max(0, min(src_w - 16, int(round(box[0] * src_w))))
        by = max(0, min(src_h - 16, int(round(box[1] * src_h))))
        bw = max(16, min(src_w - bx, int(round(box[2] * src_w))))
        bh = max(16, min(src_h - by, int(round(box[3] * src_h))))

        top_w, top_h, top_x, top_y = _cover_crop_box(bx, by, bw, bh, 1080, 768)
        bot_w, bot_h, bot_x, bot_y = _cover_crop_box(0, 0, src_w, src_h, 1080, 1152)

        fg_chain = (
            "[0:v]split=2[topsrc][botsrc];"
            f"[topsrc]crop=w={top_w}:h={top_h}:x={top_x}:y={top_y},scale=1080:768:flags=lanczos[top];"
            f"[botsrc]crop=w={bot_w}:h={bot_h}:x={bot_x}:y={bot_y},scale=1080:1152:flags=lanczos[bot];"
            "[top][bot]vstack=inputs=2,setsar=1"
        )
        return fg_chain, True

    raise ValueError(f"Unsupported layout '{layout}'. Valid: {VALID_LAYOUTS}")


def render_clip(
    job_dir: Path,
    clip_id: str,
    layout: str | None = None,
    caption_preset: str | None = None,
    cam_box: list[float] | None = None,
    no_captions: bool = False,
    headline: str | None = None,
    no_headline: bool = False,
    headline_duration: float | None = None,
    crf: int = 22,
    preset: str = "fast",
) -> dict[str, Any]:
    plan_path = job_dir / "plan.json"
    plan_clip: dict[str, Any] = {}
    if plan_path.is_file():
        plan_data = read_json(plan_path)
        plan_clip = next(
            (c for c in (plan_data.get("clips") or []) if c.get("id") == clip_id),
            {},
        )

    resolved_layout = layout or plan_clip.get("layout") or "center_crop"
    if resolved_layout not in VALID_LAYOUTS:
        raise ValueError(f"Invalid layout '{resolved_layout}'. Must be one of {VALID_LAYOUTS}")

    resolved_preset = caption_preset or plan_clip.get("caption_preset") or get_default_caption_preset()
    resolved_cam_box = cam_box or plan_clip.get("cam_box")
    raw_headline = None if no_headline else (headline if headline is not None else plan_clip.get("headline"))
    resolved_headline = str(raw_headline).strip() if raw_headline else None
    resolved_hl_dur = (
        headline_duration if headline_duration is not None else plan_clip.get("headline_duration")
    )

    raw_rel = f"clips/raw/{clip_id}.mp4"
    raw_mp4 = job_dir / raw_rel
    if not raw_mp4.is_file():
        raise FileNotFoundError(f"Raw clip not found: {raw_mp4}")

    probe = probe_media(raw_mp4)
    if probe["width"] <= 0 or probe["height"] <= 0:
        raise RuntimeError(f"Invalid video dimensions in {raw_mp4}: {probe}")

    rendered_dir = job_dir / "clips" / "rendered"
    rendered_dir.mkdir(parents=True, exist_ok=True)
    out_rel = f"clips/rendered/{clip_id}.mp4"
    out_mp4 = job_dir / out_rel

    ass_rel: str | None = None
    words: list[dict[str, Any]] = []
    words_path = job_dir / "clips" / "raw" / f"{clip_id}_words.json"
    if not no_captions and words_path.is_file():
        words_payload = read_json(words_path)
        words = (words_payload.get("words") if isinstance(words_payload, dict) else words_payload) or []

    if words or resolved_headline:
        ass_rel = f"clips/rendered/{clip_id}.ass"
        build_ass_from_words(
            words=words,
            preset_name=resolved_preset,
            output_path=job_dir / ass_rel,
            headline=resolved_headline,
            headline_duration=resolved_hl_dur,
            clip_duration=probe["duration"],
            layout=resolved_layout,
        )

    filter_expr, uses_complex = _build_layout_filter(
        layout=resolved_layout,
        raw_mp4=raw_mp4,
        src_w=probe["width"],
        src_h=probe["height"],
        cam_box=resolved_cam_box,
    )

    if ass_rel:
        # Use relative forward-slash path with cwd=job_dir so Windows drive colons never break libass.
        if uses_complex:
            filter_expr = f"{filter_expr}[pre_sub];[pre_sub]ass={ass_rel}[vout]"
        else:
            filter_expr = f"{filter_expr},ass={ass_rel}"

    ffmpeg = find_binary("ffmpeg")
    cmd = [str(ffmpeg), "-y", "-i", raw_rel]
    if uses_complex:
        if ass_rel:
            cmd.extend(["-filter_complex", filter_expr, "-map", "[vout]"])
        else:
            cmd.extend(["-filter_complex", f"{filter_expr}[vout]", "-map", "[vout]"])
        if probe["has_audio"]:
            cmd.extend(["-map", "0:a?"])
    else:
        cmd.extend(["-vf", filter_expr])

    if probe["has_audio"]:
        cmd.extend(
            [
                "-af",
                "loudnorm=I=-14:TP=-1.5:LRA=11",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
            ]
        )
    else:
        cmd.append("-an")

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-movflags",
            "+faststart",
            out_rel,
        ]
    )

    proc = subprocess.run(cmd, cwd=str(job_dir), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg render failed for {clip_id}: {proc.stderr[-1200:]}")

    out_probe = probe_media(out_mp4)
    return {
        "clip_id": clip_id,
        "layout": resolved_layout,
        "caption_preset": resolved_preset if words else None,
        "headline": resolved_headline,
        "output": str(out_mp4),
        "ass_file": str(job_dir / ass_rel) if ass_rel else None,
        "width": out_probe["width"],
        "height": out_probe["height"],
        "duration": out_probe["duration"],
        "vcodec": out_probe["vcodec"],
        "acodec": out_probe["acodec"],
        "size_bytes": out_mp4.stat().st_size,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a vertical 9:16 clip with captions.")
    parser.add_argument("--job-dir", required=True, help="Path to job directory.")
    parser.add_argument("--clip-id", required=True, help="Clip ID (e.g. clip_01).")
    parser.add_argument("--layout", choices=VALID_LAYOUTS, default=None, help="Layout mode override.")
    parser.add_argument("--caption-preset", default=None, help="Caption preset name override.")
    parser.add_argument("--cam-box", default=None, help="Normalized cam box 'x,y,w,h' for split_screen.")
    parser.add_argument("--no-captions", action="store_true", help="Disable burned-in ASS captions.")
    parser.add_argument("--headline", default=None, help="In-video top headline override.")
    parser.add_argument("--no-headline", action="store_true", help="Disable in-video top headline.")
    parser.add_argument("--headline-duration", type=float, default=None, help="Headline duration in seconds.")
    parser.add_argument("--crf", type=int, default=22, help="x264 CRF quality (default 22).")
    parser.add_argument("--preset", default="fast", help="x264 preset (default fast).")
    args = parser.parse_args(argv)

    cam_box: list[float] | None = None
    if args.cam_box:
        parts = [float(x.strip()) for x in args.cam_box.split(",")]
        if len(parts) != 4:
            raise ValueError("--cam-box must have 4 comma-separated floats: x,y,w,h")
        cam_box = parts

    result = render_clip(
        job_dir=Path(args.job_dir).resolve(),
        clip_id=args.clip_id,
        layout=args.layout,
        caption_preset=args.caption_preset,
        cam_box=cam_box,
        no_captions=args.no_captions,
        headline=args.headline,
        no_headline=args.no_headline,
        headline_duration=args.headline_duration,
        crf=args.crf,
        preset=args.preset,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
