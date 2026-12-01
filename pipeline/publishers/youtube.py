"""YouTube Data API v3 Shorts publisher (defaults strictly to private)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pipeline.common import SECRETS_DIR, probe_media, read_json, write_json

YOUTUBE_UPLOAD_SCOPE = ["https://www.googleapis.com/auth/youtube.upload"]
CLIENT_SECRET_FILE = SECRETS_DIR / "youtube_client_secret.json"
TOKEN_FILE = SECRETS_DIR / "youtube_token.json"


def _prepare_youtube_payload(
    clip_copy: dict[str, Any],
    video_path: Path,
    privacy: str,
    publish_at: str | None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    yt = clip_copy.get("youtube") or {}
    title = str(yt.get("title") or clip_copy.get("id") or "Short Clip").strip()
    description = str(yt.get("description") or "").strip()
    tags = [str(t).lstrip("#").strip() for t in (yt.get("tags") or []) if str(t).strip()]
    category_id = str(yt.get("category_id") or "22")

    if "#shorts" not in title.lower() and "#shorts" not in description.lower():
        if len(title) <= 92:
            title = f"{title} #Shorts"
        else:
            description = f"{description}\n\n#Shorts".strip()

    if len(title) > 100:
        title = title[:97].rstrip() + "..."
    if len(description) > 5000:
        description = description[:4997].rstrip() + "..."

    probe = probe_media(video_path)
    warnings: list[str] = []
    if probe["height"] <= probe["width"]:
        warnings.append(
            f"Video {video_path.name} is not vertical ({probe['width']}x{probe['height']})."
        )
    if probe["duration"] > 180.0:
        warnings.append(
            f"Video {video_path.name} is {probe['duration']}s (> 180s Shorts threshold)."
        )

    effective_privacy = privacy
    status_obj: dict[str, Any] = {
        "privacyStatus": effective_privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at:
        if effective_privacy != "private":
            warnings.append(
                "YouTube requires privacyStatus='private' when scheduling publishAt; overriding to 'private'."
            )
            status_obj["privacyStatus"] = "private"
        status_obj["publishAt"] = publish_at

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags[:30],
            "categoryId": category_id,
        },
        "status": status_obj,
    }
    return body, warnings, probe


def _get_youtube_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), YOUTUBE_UPLOAD_SCOPE)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(line_buffering=True)
            flow = InstalledAppFlow.from_client_secrets_file(
                str(CLIENT_SECRET_FILE), YOUTUBE_UPLOAD_SCOPE
            )
            creds = flow.run_local_server(
                port=0,
                open_browser=True,
                authorization_prompt_message="OAUTH_LOGIN_URL: {url}",
                access_type="offline",
                prompt="consent",
            )
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def _is_quota_exceeded_error(exc: Exception) -> bool:
    """Return True when a Google API HttpError indicates daily upload quota exhaustion."""
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    try:
        status_code = int(status) if status is not None else int(getattr(exc, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status_code = 0

    raw_content = getattr(exc, "content", b"")
    if isinstance(raw_content, bytes):
        content_text = raw_content.decode("utf-8", errors="ignore")
    else:
        content_text = str(raw_content or "")
    combined = f"{exc} {content_text}"
    if "uploadLimitExceeded" in combined and status_code in (400, 403):
        return True
    return status_code == 403 and (
        "quotaExceeded" in combined or "dailyLimitExceeded" in combined
    )


def publish_youtube(
    job_dir: Path,
    copy_path: Path,
    clip_id: str | None = None,
    privacy: str = "private",
    publish_at: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    max_uploads: int | None = None,
) -> dict[str, Any]:
    copy_data = read_json(copy_path)
    entries = copy_data.get("clips") or []
    if clip_id:
        entries = [c for c in entries if c.get("id") == clip_id]
    if not entries:
        raise ValueError("No matching clips found in copy.json.")

    if not dry_run and not CLIENT_SECRET_FILE.is_file():
        raise FileNotFoundError(
            f"OAuth-Client-Datei fehlt: {CLIENT_SECRET_FILE}. "
            "Bitte richte zuerst YouTube OAuth gemäß docs/YOUTUBE_OAUTH_SETUP.md ein "
            "(oder starte mit --dry-run zum Testen)."
        )

    results_path = job_dir / "publish_results.json"
    existing = read_json(results_path) if results_path.is_file() else {"youtube": {}}
    yt_results = existing.setdefault("youtube", {})

    service = None
    output_items: list[dict[str, Any]] = []
    uploads_this_run = 0
    quota_exceeded = False

    for idx, entry in enumerate(entries):
        cid = str(entry["id"])
        existing_record = yt_results.get(cid)
        if (
            not dry_run
            and not force
            and isinstance(existing_record, dict)
            and existing_record.get("status") == "uploaded"
        ):
            output_items.append({**existing_record, "skipped_already_uploaded": True})
            continue

        if not dry_run and max_uploads is not None and uploads_this_run >= max_uploads:
            output_items.append({"clip_id": cid, "status": "deferred_max_uploads"})
            continue

        video_path = job_dir / "clips" / "rendered" / f"{cid}.mp4"
        if not video_path.is_file():
            raise FileNotFoundError(f"Rendered clip not found: {video_path}")

        body, warnings, probe = _prepare_youtube_payload(
            clip_copy=entry,
            video_path=video_path,
            privacy=privacy,
            publish_at=publish_at,
        )

        if dry_run:
            output_items.append(
                {
                    "clip_id": cid,
                    "dry_run": True,
                    "video_path": str(video_path),
                    "size_bytes": video_path.stat().st_size,
                    "probe": probe,
                    "warnings": warnings,
                    "body": body,
                }
            )
            continue

        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload

        if service is None:
            service = _get_youtube_service()

        media = MediaFileUpload(
            str(video_path),
            mimetype="video/mp4",
            chunksize=4 * 1024 * 1024,
            resumable=True,
        )
        try:
            request = service.videos().insert(
                part="snippet,status",
                body=body,
                media_body=media,
            )
            response = None
            while response is None:
                _, response = request.next_chunk()
        except HttpError as exc:
            if not _is_quota_exceeded_error(exc):
                raise
            quota_exceeded = True
            output_items.append(
                {
                    "clip_id": cid,
                    "status": "deferred_quota",
                    "error": "YouTube daily upload or API quota limit exceeded",
                }
            )
            for rem in entries[idx + 1 :]:
                rem_id = str(rem["id"])
                rem_existing = yt_results.get(rem_id)
                if (
                    not force
                    and isinstance(rem_existing, dict)
                    and rem_existing.get("status") == "uploaded"
                ):
                    output_items.append({**rem_existing, "skipped_already_uploaded": True})
                else:
                    output_items.append(
                        {
                            "clip_id": rem_id,
                            "status": "deferred_quota",
                            "error": "YouTube daily upload or API quota limit exceeded",
                        }
                    )
            break

        video_id = response["id"]
        record = {
            "clip_id": cid,
            "status": "uploaded",
            "video_id": video_id,
            "privacy": body["status"]["privacyStatus"],
            "watch_url": f"https://youtube.com/shorts/{video_id}",
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "title": body["snippet"]["title"],
            "warnings": warnings,
        }
        yt_results[cid] = record
        write_json(results_path, existing)
        uploads_this_run += 1
        output_items.append(record)

    return {
        "job_dir": str(job_dir),
        "dry_run": dry_run,
        "quota_exceeded": quota_exceeded,
        "results": output_items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload rendered clips to YouTube Shorts.")
    parser.add_argument("--job-dir", required=True, help="Path to job directory.")
    parser.add_argument("--copy", default=None, help="Path to copy.json (defaults to <job-dir>/copy.json).")
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    parser.add_argument(
        "--privacy",
        choices=["private", "unlisted", "public"],
        default="private",
        help="YouTube privacy status (default: private).",
    )
    parser.add_argument("--publish-at", default=None, help="Optional ISO-8601 scheduled UTC timestamp.")
    parser.add_argument("--force", action="store_true", help="Re-upload clips even if already uploaded.")
    parser.add_argument("--max-uploads", type=int, default=None, help="Maximum uploads to perform in this run.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print payload without uploading.")
    args = parser.parse_args(argv)

    job_dir = Path(args.job_dir).resolve()
    copy_path = Path(args.copy).resolve() if args.copy else (job_dir / "copy.json")

    try:
        summary = publish_youtube(
            job_dir=job_dir,
            copy_path=copy_path,
            clip_id=args.clip_id,
            privacy=args.privacy,
            publish_at=args.publish_at,
            dry_run=args.dry_run,
            force=args.force,
            max_uploads=args.max_uploads,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 3 if summary.get("quota_exceeded") else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
