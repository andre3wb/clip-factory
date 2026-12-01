"""Generate 3-frame QA contact sheets for rendered clips."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from pipeline.common import find_binary, probe_media


def generate_qa_sheets(job_dir: Path, clip_id: str | None = None) -> dict[str, Any]:
    rendered_dir = job_dir / "clips" / "rendered"
    qa_dir = job_dir / "clips" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)

    if clip_id:
        targets = [rendered_dir / f"{clip_id}.mp4"]
    else:
        targets = sorted(rendered_dir.glob("*.mp4"))

    targets = [p for p in targets if p.is_file()]
    if not targets:
        raise FileNotFoundError(f"No rendered clips found in {rendered_dir}")

    ffmpeg = find_binary("ffmpeg")
    sheets: list[dict[str, Any]] = []

    for mp4 in targets:
        cid = mp4.stem
        probe = probe_media(mp4)
        dur = max(0.5, probe["duration"])
        timestamps = [round(dur * frac, 3) for frac in (0.15, 0.50, 0.85)]
        out_sheet = qa_dir / f"{cid}_sheet.jpg"

        cmd = [
            str(ffmpeg),
            "-y",
            "-ss",
            f"{timestamps[0]:.3f}",
            "-i",
            str(mp4),
            "-ss",
            f"{timestamps[1]:.3f}",
            "-i",
            str(mp4),
            "-ss",
            f"{timestamps[2]:.3f}",
            "-i",
            str(mp4),
            "-filter_complex",
            "[0:v]scale=360:-2[a];[1:v]scale=360:-2[b];[2:v]scale=360:-2[c];[a][b][c]hstack=inputs=3",
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out_sheet),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not out_sheet.is_file():
            raise RuntimeError(f"QA sheet generation failed for {cid}: {proc.stderr[-800:]}")

        sheets.append(
            {
                "clip_id": cid,
                "sheet": str(out_sheet),
                "timestamps": timestamps,
            }
        )

    return {"job_dir": str(job_dir), "sheets": sheets}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create 3-frame QA contact sheets.")
    parser.add_argument("--job-dir", required=True, help="Path to job directory.")
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    args = parser.parse_args(argv)

    result = generate_qa_sheets(Path(args.job_dir).resolve(), clip_id=args.clip_id)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
