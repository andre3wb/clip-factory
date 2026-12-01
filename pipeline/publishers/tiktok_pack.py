"""Export Ready-to-Post TikTok clip packages and a unified SUMMARY.md."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from pipeline.common import read_json, slugify, write_json


def _format_tiktok_caption(tiktok_copy: dict[str, Any]) -> tuple[str, list[str]]:
    caption = str(tiktok_copy.get("caption") or "").strip()
    raw_tags = tiktok_copy.get("hashtags") or []
    hashtags: list[str] = []
    for tag in raw_tags:
        clean = str(tag).strip().lstrip("#")
        if clean:
            hashtags.append(f"#{clean}")

    tag_line = " ".join(hashtags)
    if caption and tag_line and tag_line not in caption:
        full_text = f"{caption}\n\n{tag_line}"
    else:
        full_text = caption or tag_line

    if len(full_text) > 2200:
        full_text = full_text[:2197].rstrip() + "..."
    return full_text, hashtags


def build_tiktok_pack(
    job_dir: Path,
    copy_path: Path,
    clip_id: str | None = None,
) -> dict[str, Any]:
    copy_data = read_json(copy_path)
    entries = copy_data.get("clips") or []
    if clip_id:
        entries = [c for c in entries if c.get("id") == clip_id]
    if not entries:
        raise ValueError("No matching clips found in copy.json.")

    results_path = job_dir / "publish_results.json"
    publish_results = read_json(results_path) if results_path.is_file() else {}
    yt_map = publish_results.get("youtube") or {}
    tt_map = publish_results.get("tiktok") or {}

    ready_root = job_dir / "ready_to_post"
    tiktok_root = ready_root / "tiktok"
    tiktok_root.mkdir(parents=True, exist_ok=True)

    packed: list[dict[str, Any]] = []
    summary_sections: list[str] = [
        f"# Ready-to-Post Summary ({job_dir.name})",
        "",
    ]

    for entry in entries:
        cid = str(entry["id"])
        src_mp4 = job_dir / "clips" / "rendered" / f"{cid}.mp4"
        if not src_mp4.is_file():
            raise FileNotFoundError(f"Rendered clip not found: {src_mp4}")

        yt_copy = entry.get("youtube") or {}
        tt_copy = entry.get("tiktok") or {}
        slug_base = yt_copy.get("title") or tt_copy.get("caption") or cid
        slug = slugify(str(slug_base), max_len=45)

        clip_out_dir = tiktok_root / cid
        clip_out_dir.mkdir(parents=True, exist_ok=True)
        dest_mp4 = clip_out_dir / f"{slug}.mp4"
        shutil.copy2(src_mp4, dest_mp4)

        full_caption, hashtags = _format_tiktok_caption(tt_copy)
        caption_file = clip_out_dir / "caption.txt"
        caption_file.write_text(full_caption + "\n", encoding="utf-8")

        meta = {
            "clip_id": cid,
            "video_file": str(dest_mp4),
            "caption": full_caption,
            "hashtags": hashtags,
            "youtube": yt_copy,
        }
        meta_file = write_json(clip_out_dir / "metadata.json", meta)

        yt_info = yt_map.get(cid)
        if isinstance(yt_info, dict) and yt_info.get("status") == "uploaded":
            if yt_info.get("scheduled_for"):
                yt_status = (
                    f"Scheduled in YouTube Studio for {yt_info.get('scheduled_for')} -> "
                    f"{yt_info.get('studio_url')}"
                )
            else:
                yt_status = f"Uploaded ({yt_info.get('privacy', 'private')}) -> {yt_info.get('studio_url')}"
        else:
            yt_status = "Not uploaded yet (run `pipeline.publishers.youtube_browser` or `pipeline.publishers.youtube`)"

        tt_info = tt_map.get(cid)
        if isinstance(tt_info, dict) and tt_info.get("status") == "uploaded":
            tt_mode = tt_info.get("mode", "inbox")
            tt_state = tt_info.get("tiktok_status", "sent")
            if tt_mode == "browser_schedule":
                tt_status = (
                    f"Scheduled in TikTok Studio for {tt_info.get('scheduled_for')} "
                    f"(privacy={tt_info.get('privacy', 'public')}, state={tt_state}) -> "
                    "Open TikTok Studio Content to review/reschedule"
                )
            elif tt_mode == "browser_draft":
                tt_status = (
                    f"Saved as draft in TikTok Studio (state={tt_state}) -> Open TikTok Studio Drafts to post"
                )
            else:
                tt_hint = " -> Check TikTok app notifications to post" if tt_mode == "inbox" else ""
                tt_status = (
                    f"Uploaded ({tt_mode}, publish_id={tt_info.get('publish_id')}, state={tt_state}){tt_hint}"
                )
        else:
            tt_status = (
                "Local pack ready (run `pipeline.publishers.tiktok_browser` or `pipeline.publishers.tiktok_api`)"
            )

        summary_sections.extend(
            [
                f"## {cid}: {yt_copy.get('title', slug)}",
                f"- **Video file:** `{dest_mp4}`",
                f"- **YouTube status:** {yt_status}",
                f"- **TikTok status:** {tt_status}",
                f"- **YouTube title:** {yt_copy.get('title', '')}",
                f"- **TikTok caption file:** `{caption_file}`",
                "",
                "```text",
                full_caption,
                "```",
                "",
            ]
        )

        packed.append(
            {
                "clip_id": cid,
                "video_file": str(dest_mp4),
                "caption_file": str(caption_file),
                "metadata_file": str(meta_file),
            }
        )

    summary_path = ready_root / "SUMMARY.md"
    summary_path.write_text("\n".join(summary_sections), encoding="utf-8")
    return {
        "job_dir": str(job_dir),
        "summary_file": str(summary_path),
        "clips": packed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create TikTok Ready-to-Post packages.")
    parser.add_argument("--job-dir", required=True, help="Path to job directory.")
    parser.add_argument("--copy", default=None, help="Path to copy.json (defaults to <job-dir>/copy.json).")
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    args = parser.parse_args(argv)

    job_dir = Path(args.job_dir).resolve()
    copy_path = Path(args.copy).resolve() if args.copy else (job_dir / "copy.json")

    result = build_tiktok_pack(job_dir=job_dir, copy_path=copy_path, clip_id=args.clip_id)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
