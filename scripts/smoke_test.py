"""End-to-end smoke test verifying ingest, 4 render layouts, ASS captions, QA, TikTok pack, and YouTube dry-run."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline.common import find_binary, probe_media, write_json


def _run(cmd: list[str], cwd: Path) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Clip Factory synthetic smoke test.")
    parser.add_argument(
        "--work-dir",
        default="jobs/smoke_test",
        help="Writable directory where the smoke test job will be created.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    work_dir = Path(args.work_dir).resolve()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    source_dir = work_dir / "_input"
    source_dir.mkdir(parents=True, exist_ok=True)
    sample_mp4 = source_dir / "synthetic_sample.mp4"

    ffmpeg = find_binary("ffmpeg")
    print("[1/7] Generating 12s 1280x720 synthetic test video with audio...")
    _run(
        [
            str(ffmpeg),
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30:duration=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=12",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(sample_mp4),
        ],
        cwd=repo_root,
    )

    jobs_parent = work_dir.parent
    job_id = work_dir.name

    print("[2/7] Running pipeline.ingest on synthetic local video...")
    ingest_out = _run(
        [
            sys.executable,
            "-m",
            "pipeline.ingest",
            str(sample_mp4),
            "--jobs-dir",
            str(jobs_parent),
            "--job-id",
            job_id,
            "--skip-whisper",
            "--frames",
            "4",
        ],
        cwd=repo_root,
    )
    ingest_json = json.loads(ingest_out)
    assert (work_dir / "metadata.json").is_file(), "metadata.json missing"
    assert len(ingest_json["metadata"]["sample_frames"]) == 4, "Expected 4 sample frames"

    print("[3/7] Writing plan.json covering all 4 layouts and running cut_and_transcribe...")
    plan = {
        "job_id": job_id,
        "clips": [
            {
                "id": "clip_01",
                "start": 0.0,
                "end": 3.0,
                "layout": "center_crop",
                "caption_preset": "hormozi_yellow",
                "headline": "Test Headline für Center Crop",
                "cam_box": None,
                "hook": "Test center crop",
            },
            {
                "id": "clip_02",
                "start": 3.0,
                "end": 6.0,
                "layout": "blur_bg",
                "caption_preset": "neon_cyan",
                "headline": "So sieht die *neue* Headline aus",
                "cam_box": None,
                "hook": "Test blur background",
            },
            {
                "id": "clip_03",
                "start": 6.0,
                "end": 9.0,
                "layout": "face_track",
                "caption_preset": "clean_white",
                "headline": "Face Tracking mit In-Video Headline",
                "cam_box": None,
                "hook": "Test face track fallback",
            },
            {
                "id": "clip_04",
                "start": 9.0,
                "end": 12.0,
                "layout": "split_screen",
                "caption_preset": "hormozi_yellow",
                "headline": "Split Screen mit Top Headline",
                "cam_box": [0.68, 0.04, 0.28, 0.36],
                "hook": "Test split screen",
            },
        ],
    }
    plan_path = write_json(work_dir / "plan.json", plan)

    _run(
        [
            sys.executable,
            "-m",
            "pipeline.cut_and_transcribe",
            "--job-dir",
            str(work_dir),
            "--plan",
            str(plan_path),
            "--skip-whisper",
        ],
        cwd=repo_root,
    )

    sample_words = [
        {"start": 0.15, "end": 0.65, "word": "Dieser"},
        {"start": 0.68, "end": 1.15, "word": "Clip"},
        {"start": 1.18, "end": 1.65, "word": "zeigt"},
        {"start": 1.75, "end": 2.25, "word": "dynamische"},
        {"start": 2.28, "end": 2.85, "word": "Untertitel!"},
    ]
    for clip in plan["clips"]:
        cid = clip["id"]
        assert (work_dir / "clips" / "raw" / f"{cid}.mp4").is_file(), f"Missing raw {cid}"
        write_json(
            work_dir / "clips" / "raw" / f"{cid}_words.json",
            {"clip_id": cid, "language": "de", "duration": 3.0, "words": sample_words},
        )

    print("[4/7] Rendering all 4 layouts with ASS captions and probing outputs...")
    for clip in plan["clips"]:
        cid = clip["id"]
        _run(
            [
                sys.executable,
                "-m",
                "pipeline.render",
                "--job-dir",
                str(work_dir),
                "--clip-id",
                cid,
                "--preset",
                "ultrafast",
            ],
            cwd=repo_root,
        )
        rendered_mp4 = work_dir / "clips" / "rendered" / f"{cid}.mp4"
        assert rendered_mp4.is_file(), f"Missing rendered {cid}.mp4"
        info = probe_media(rendered_mp4)
        assert info["width"] == 1080, f"{cid} width={info['width']} != 1080"
        assert info["height"] == 1920, f"{cid} height={info['height']} != 1920"
        assert info["vcodec"] == "h264", f"{cid} vcodec={info['vcodec']} != h264"
        assert info["acodec"] == "aac", f"{cid} acodec={info['acodec']} != aac"
        assert 2.5 <= info["duration"] <= 3.5, f"{cid} unexpected duration={info['duration']}"

        ass_path = work_dir / "clips" / "rendered" / f"{cid}.ass"
        assert ass_path.is_file(), f"Missing ASS {ass_path}"
        ass_text = ass_path.read_text(encoding="utf-8")
        hl_style = next(
            (ln for ln in ass_text.splitlines() if ln.startswith("Style: Headline,")), ""
        )
        hl_dlg = next(
            (ln for ln in ass_text.splitlines() if ",Headline,," in ln), ""
        )
        assert hl_style.startswith("Style: Headline,Arial,"), f"{cid} bad headline style: {hl_style}"
        assert ",0,0,1," in hl_style and ",0,0,3," not in hl_style, (
            f"{cid} expected BorderStyle=1 in headline style: {hl_style}"
        )
        if cid == "clip_01":
            assert "TEST HEADLINE" in hl_dlg and "\\c&H0000D7FF&" in hl_dlg, (
                f"{cid} unexpected headline dialogue: {hl_dlg}"
            )
        elif cid == "clip_02":
            assert "*" not in hl_dlg and "{\\c&H00FFFF00&}NEUE{\\c&H00FFFFFF&}" in hl_dlg, (
                f"{cid} unexpected explicit accent headline dialogue: {hl_dlg}"
            )
        elif cid == "clip_03":
            assert "Face Tracking" in hl_dlg and "\\c&" not in hl_dlg, (
                f"{cid} unexpected clean_white headline dialogue: {hl_dlg}"
            )

    print("[5/7] Generating QA contact sheets...")
    qa_out = _run(
        [sys.executable, "-m", "pipeline.qa_frames", "--job-dir", str(work_dir)],
        cwd=repo_root,
    )
    qa_json = json.loads(qa_out)
    assert len(qa_json["sheets"]) == 4, "Expected 4 QA sheets"
    for item in qa_json["sheets"]:
        sheet_path = Path(item["sheet"])
        assert sheet_path.is_file() and sheet_path.stat().st_size > 0, f"Invalid QA sheet {sheet_path}"

    print("[6/7] Building TikTok Ready-to-Post pack...")
    copy_payload = {
        "job_id": job_id,
        "clips": [
            {
                "id": clip["id"],
                "youtube": {
                    "title": f"Smoke Test {clip['layout']} #Shorts",
                    "description": f"Synthetic smoke test clip ({clip['layout']}).\n\n#Shorts",
                    "tags": ["Shorts", "Test", clip["layout"]],
                    "category_id": "22",
                },
                "tiktok": {
                    "caption": f"Smoke test layout: {clip['layout']}",
                    "hashtags": ["fyp", "test", clip["layout"]],
                },
            }
            for clip in plan["clips"]
        ],
    }
    write_json(work_dir / "copy.json", copy_payload)

    tt_out = _run(
        [sys.executable, "-m", "pipeline.publishers.tiktok_pack", "--job-dir", str(work_dir)],
        cwd=repo_root,
    )
    tt_json = json.loads(tt_out)
    assert Path(tt_json["summary_file"]).is_file(), "SUMMARY.md missing"
    assert len(tt_json["clips"]) == 4, "Expected 4 packed TikTok clips"
    for packed in tt_json["clips"]:
        assert Path(packed["video_file"]).is_file()
        assert Path(packed["caption_file"]).is_file()
        assert Path(packed["metadata_file"]).is_file()

    print("[7/7] Running YouTube publisher --dry-run...")
    yt_out = _run(
        [
            sys.executable,
            "-m",
            "pipeline.publishers.youtube",
            "--job-dir",
            str(work_dir),
            "--dry-run",
        ],
        cwd=repo_root,
    )
    yt_json = json.loads(yt_out)
    assert yt_json["dry_run"] is True
    assert len(yt_json["results"]) == 4
    for item in yt_json["results"]:
        assert item["body"]["status"]["privacyStatus"] == "private"
        assert "#Shorts" in item["body"]["snippet"]["title"]

    print("SMOKE TEST PASSED: All 4 layouts, captions, QA sheets, TikTok pack, and YouTube dry-run succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
