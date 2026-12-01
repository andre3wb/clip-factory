"""Official TikTok Content Posting API v2 publisher (defaults strictly to inbox draft upload)."""

from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any
import urllib.parse
import webbrowser

import requests

from pipeline.common import SECRETS_DIR, probe_media, read_json, write_json
from pipeline.publishers.tiktok_pack import _format_tiktok_caption

CLIENT_SECRET_FILE = SECRETS_DIR / "tiktok_client_secret.json"
TOKEN_FILE = SECRETS_DIR / "tiktok_token.json"
PENDING_OAUTH_FILE = SECRETS_DIR / "tiktok_oauth_pending.json"

AUTH_BASE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
INBOX_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
DIRECT_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
STATUS_FETCH_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"

MAX_SINGLE_CHUNK = 64 * 1024 * 1024
DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024
TERMINAL_PUBLISH_STATUSES = {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"}
RATE_LIMIT_ERROR_CODES = {
    "spam_risk_too_many_pending_share",
    "spam_risk_user_banned_from_posting",
    "spam_risk_too_many_posts",
    "rate_limit_exceeded",
    "reached_active_user_cap",
}


def _generate_pkce_pair() -> tuple[str, str]:
    """Generate (code_verifier, code_challenge) using TikTok Desktop's SHA-256 hex format."""
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = hashlib.sha256(code_verifier.encode("utf-8")).hexdigest()
    return code_verifier, code_challenge


def _compute_chunk_plan(video_size: int) -> tuple[int, int]:
    """Compute (chunk_size, total_chunk_count) honoring TikTok's chunking limits."""
    if video_size <= 0:
        raise ValueError(f"Video file must be non-empty, got {video_size} bytes.")
    if video_size <= MAX_SINGLE_CHUNK:
        return video_size, 1
    total_chunks = max(1, video_size // DEFAULT_CHUNK_SIZE)
    return DEFAULT_CHUNK_SIZE, total_chunks


def _load_client_config() -> dict[str, str]:
    """Load TikTok OAuth app credentials from secrets/tiktok_client_secret.json."""
    if not CLIENT_SECRET_FILE.is_file():
        raise FileNotFoundError(
            f"TikTok-Client-Datei fehlt: {CLIENT_SECRET_FILE}. "
            "Bitte lege client_key, client_secret und redirect_uri dort ab."
        )
    raw = read_json(CLIENT_SECRET_FILE)
    client_key = str(raw.get("client_key") or "").strip()
    client_secret = str(raw.get("client_secret") or "").strip()
    redirect_uri = str(raw.get("redirect_uri") or "http://127.0.0.1:8765/callback/").strip()
    if not client_key or not client_secret:
        raise ValueError(f"client_key or client_secret missing in {CLIENT_SECRET_FILE}.")
    default_platform = (
        "desktop"
        if redirect_uri.startswith(("http://127.0.0.1", "http://localhost"))
        else "web"
    )
    platform = str(raw.get("platform") or default_platform).strip().lower()
    return {
        "client_key": client_key,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "platform": platform,
        "environment": str(raw.get("environment") or "sandbox").strip(),
    }


def _required_scopes(mode: str, include_publish_scope: bool = False) -> list[str]:
    scopes = ["user.info.basic", "video.upload"]
    if mode == "direct" or include_publish_scope:
        scopes.append("video.publish")
    return scopes


def _token_has_scopes(token_data: dict[str, Any], required_scopes: list[str]) -> bool:
    scope_str = str(token_data.get("scope") or "")
    granted = {item.strip() for item in re.split(r"[,\s]+", scope_str) if item.strip()}
    return all(req in granted for req in required_scopes)


def _save_token_response(
    raw_token: dict[str, Any], prev_token: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Normalize and persist a TikTok OAuth v2 token payload to secrets/tiktok_token.json."""
    payload = raw_token.get("data") if isinstance(raw_token.get("data"), dict) else raw_token
    err = raw_token.get("error") or payload.get("error")
    if err:
        desc = raw_token.get("error_description") or payload.get("error_description") or ""
        raise RuntimeError(f"TikTok OAuth token error '{err}': {desc}".strip())

    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError(f"TikTok OAuth response missing access_token: {raw_token}")

    now = int(time.time())
    prev = prev_token or {}
    expires_in = int(payload.get("expires_in") or 86400)
    refresh_token = str(payload.get("refresh_token") or prev.get("refresh_token") or "").strip()
    refresh_expires_in = int(
        payload.get("refresh_expires_in") or prev.get("refresh_expires_in") or 0
    )
    refresh_expires_at = (
        now + int(payload["refresh_expires_in"])
        if payload.get("refresh_expires_in")
        else int(prev.get("refresh_expires_at") or (now + refresh_expires_in if refresh_expires_in else 0))
    )

    normalized = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "open_id": str(payload.get("open_id") or prev.get("open_id") or ""),
        "scope": str(payload.get("scope") or prev.get("scope") or ""),
        "token_type": str(payload.get("token_type") or "Bearer"),
        "expires_in": expires_in,
        "expires_at": now + expires_in,
        "refresh_expires_in": refresh_expires_in,
        "refresh_expires_at": refresh_expires_at,
        "obtained_at": now,
    }
    write_json(TOKEN_FILE, normalized)
    return normalized


def _refresh_access_token(
    cfg: dict[str, str], token_data: dict[str, Any]
) -> dict[str, Any] | None:
    refresh_tok = str(token_data.get("refresh_token") or "").strip()
    refresh_exp = float(token_data.get("refresh_expires_at") or 0)
    if not refresh_tok or (refresh_exp and time.time() >= refresh_exp - 60):
        return None

    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_key": cfg["client_key"],
                "client_secret": cfg["client_secret"],
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
    except requests.RequestException:
        return None

    if resp.status_code >= 400:
        return None
    try:
        body = resp.json()
        return _save_token_response(body, prev_token=token_data)
    except (ValueError, RuntimeError):
        return None


def _run_oauth_login(
    cfg: dict[str, str], scopes: list[str], oauth_timeout: int = 300
) -> dict[str, Any]:
    """Run local HTTP callback server for TikTok Desktop OAuth + PKCE login."""
    redirect_uri = cfg["redirect_uri"]
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 8765)
    expected_path = (parsed.path or "/callback").rstrip("/") or "/"

    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _generate_pkce_pair()
    params = {
        "client_key": cfg["client_key"],
        "scope": ",".join(scopes),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{AUTH_BASE_URL}?{urllib.parse.urlencode(params)}"

    done_event = threading.Event()
    callback_result: dict[str, Any] = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_html(self, status_code: int, message: str) -> None:
            html = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>TikTok OAuth</title></head>"
                "<body style='font-family:sans-serif;padding:2rem;'>"
                f"<h2>{message}</h2></body></html>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_GET(self) -> None:
            req_parsed = urllib.parse.urlparse(self.path)
            req_path = (req_parsed.path or "/").rstrip("/") or "/"
            if req_path != expected_path:
                self.send_error(404, "Not Found")
                return

            qs = urllib.parse.parse_qs(req_parsed.query)
            err = (qs.get("error") or [None])[0]
            if err:
                err_desc = (qs.get("error_description") or [""])[0]
                callback_result["error"] = f"TikTok authorization failed ({err}): {err_desc}".strip()
                self._send_html(400, "TikTok-Login abgelehnt. Du kannst dieses Fenster schließen.")
                done_event.set()
                return

            recv_state = (qs.get("state") or [None])[0]
            if recv_state != state:
                callback_result["error"] = "TikTok OAuth state mismatch."
                self._send_html(400, "Ungültiger OAuth-State. Bitte Login erneut starten.")
                done_event.set()
                return

            code = (qs.get("code") or [None])[0]
            if not code:
                callback_result["error"] = "TikTok callback missing authorization code."
                self._send_html(400, "Fehlender Autorisierungscode im Callback.")
                done_event.set()
                return

            callback_result["code"] = code
            self._send_html(
                200,
                "TikTok-Login erfolgreich! Du kannst dieses Fenster jetzt schließen.",
            )
            done_event.set()

    server = HTTPServer((host, port), CallbackHandler)
    server.timeout = 1.0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    print(f"TIKTOK_OAUTH_LOGIN_URL: {auth_url}", flush=True)
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    deadline = time.monotonic() + max(10, int(oauth_timeout))
    try:
        while not done_event.is_set():
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"TikTok OAuth login timed out after {oauth_timeout}s."
                )
            server.handle_request()
    finally:
        server.server_close()

    if callback_result.get("error"):
        raise RuntimeError(str(callback_result["error"]))

    resp = requests.post(
        TOKEN_URL,
        data={
            "client_key": cfg["client_key"],
            "client_secret": cfg["client_secret"],
            "code": callback_result["code"],
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"TikTok token exchange failed ({resp.status_code}): {resp.text[:500]}"
        )
    return _save_token_response(resp.json())


def _create_auth_url(cfg: dict[str, str], scopes: list[str]) -> dict[str, Any]:
    """Build TikTok OAuth v2 authorization URL and save pending CSRF/PKCE state."""
    state = secrets.token_urlsafe(24)
    params: dict[str, str] = {
        "client_key": cfg["client_key"],
        "scope": ",".join(scopes),
        "response_type": "code",
        "redirect_uri": cfg["redirect_uri"],
        "state": state,
    }
    code_verifier: str | None = None
    if cfg.get("platform") == "desktop":
        code_verifier, code_challenge = _generate_pkce_pair()
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"

    write_json(
        PENDING_OAUTH_FILE,
        {
            "state": state,
            "redirect_uri": cfg["redirect_uri"],
            "scopes": scopes,
            "code_verifier": code_verifier,
            "created_at": int(time.time()),
        },
    )
    return {
        "auth_url": f"{AUTH_BASE_URL}?{urllib.parse.urlencode(params)}",
        "state": state,
        "redirect_uri": cfg["redirect_uri"],
        "scopes": scopes,
    }


def _exchange_callback_input(cfg: dict[str, str], callback_input: str) -> dict[str, Any]:
    """Exchange a redirected callback URL or raw auth code for TikTok OAuth tokens."""
    pending = read_json(PENDING_OAUTH_FILE) if PENDING_OAUTH_FILE.is_file() else {}
    redirect_uri = str(pending.get("redirect_uri") or cfg["redirect_uri"])
    expected_state = pending.get("state")
    code_verifier = pending.get("code_verifier")

    raw_in = str(callback_input or "").strip()
    if "?" in raw_in or raw_in.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw_in)
        qs = urllib.parse.parse_qs(parsed.query)
        err = (qs.get("error") or [None])[0]
        if err:
            err_desc = (qs.get("error_description") or [""])[0]
            raise RuntimeError(f"TikTok authorization failed ({err}): {err_desc}".strip())
        recv_state = (qs.get("state") or [None])[0]
        if expected_state and recv_state != expected_state:
            raise RuntimeError("TikTok OAuth state mismatch.")
        code = str((qs.get("code") or [""])[0]).strip()
    else:
        code = raw_in

    if not code:
        raise ValueError("Missing authorization code in callback input.")

    token_form: dict[str, str] = {
        "client_key": cfg["client_key"],
        "client_secret": cfg["client_secret"],
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if code_verifier:
        token_form["code_verifier"] = str(code_verifier)

    resp = requests.post(
        TOKEN_URL,
        data=token_form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"TikTok token exchange failed ({resp.status_code}): {resp.text[:500]}"
        )
    saved = _save_token_response(resp.json())
    if PENDING_OAUTH_FILE.is_file():
        PENDING_OAUTH_FILE.unlink(missing_ok=True)
    return saved


def _get_valid_access_token(
    required_scopes: list[str], oauth_timeout: int = 300
) -> dict[str, Any]:
    """Return a valid TikTok token payload, refreshing or running OAuth login if needed."""
    cfg = _load_client_config()
    if TOKEN_FILE.is_file():
        token_data = read_json(TOKEN_FILE)
        if _token_has_scopes(token_data, required_scopes):
            expires_at = float(token_data.get("expires_at") or 0)
            if token_data.get("access_token") and time.time() < expires_at - 120:
                return token_data
            refreshed = _refresh_access_token(cfg, token_data)
            if refreshed and _token_has_scopes(refreshed, required_scopes):
                return refreshed
    if cfg.get("platform") != "desktop":
        auth_info = _create_auth_url(cfg, required_scopes)
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)
        print(f"TIKTOK_OAUTH_LOGIN_URL: {auth_info['auth_url']}", flush=True)
        raise RuntimeError(
            "Web OAuth requires manual callback exchange: open the printed URL and run "
            "--exchange-url '<redirected_url>'."
        )
    return _run_oauth_login(cfg, required_scopes, oauth_timeout=oauth_timeout)


def _upload_file_chunks(
    upload_url: str,
    video_path: Path,
    video_size: int,
    chunk_size: int,
    total_chunks: int,
) -> None:
    """Upload MP4 bytes sequentially via PUT Content-Range requests."""
    offset = 0
    with video_path.open("rb") as fh:
        for idx in range(total_chunks):
            read_size = (video_size - offset) if idx == total_chunks - 1 else chunk_size
            chunk = fh.read(read_size)
            if not chunk:
                raise RuntimeError(
                    f"Unexpected EOF reading chunk {idx + 1}/{total_chunks} from {video_path}"
                )
            end_byte = offset + len(chunk) - 1
            headers = {
                "Content-Type": "video/mp4",
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end_byte}/{video_size}",
            }
            resp = requests.put(upload_url, data=chunk, headers=headers, timeout=180)
            if resp.status_code not in (200, 201, 206):
                raise RuntimeError(
                    f"TikTok chunk upload failed ({resp.status_code}) on chunk {idx + 1}/{total_chunks}: "
                    f"{resp.text[:400]}"
                )
            offset += len(chunk)


def _query_creator_info(access_token: str) -> dict[str, Any]:
    resp = requests.post(
        CREATOR_INFO_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        timeout=30,
    )
    body = resp.json()
    err = body.get("error") or {}
    code = str(err.get("code") or "")
    if resp.status_code >= 400 or (code and code != "ok"):
        raise RuntimeError(
            f"TikTok creator_info query failed ({resp.status_code}, {code}): {err.get('message', resp.text[:300])}"
        )
    return body.get("data") or {}


def _poll_publish_status(
    access_token: str,
    publish_id: str,
    timeout_s: float = 45.0,
    interval_s: float = 3.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    last_data: dict[str, Any] = {}
    while True:
        resp = requests.post(
            STATUS_FETCH_URL,
            json={"publish_id": publish_id},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            timeout=30,
        )
        if resp.status_code < 400:
            body = resp.json()
            last_data = body.get("data") or {}
            status = str(last_data.get("status") or "")
            if status in TERMINAL_PUBLISH_STATUSES:
                return last_data
        if time.monotonic() >= deadline:
            return last_data
        time.sleep(interval_s)


def _build_tiktok_caption(clip_copy: dict[str, Any]) -> str:
    full_caption, _ = _format_tiktok_caption(clip_copy.get("tiktok") or {})
    return full_caption


def _build_init_payload(
    mode: str,
    privacy: str,
    caption: str,
    video_size: int,
    chunk_size: int,
    total_chunks: int,
) -> dict[str, Any]:
    source_info = {
        "source": "FILE_UPLOAD",
        "video_size": video_size,
        "chunk_size": chunk_size,
        "total_chunk_count": total_chunks,
    }
    if mode == "inbox":
        return {"source_info": source_info}
    return {
        "post_info": {
            "title": caption[:2200],
            "privacy_level": privacy,
            "disable_duet": False,
            "disable_comment": False,
            "disable_stitch": False,
        },
        "source_info": source_info,
    }


def _deferred_rate_items(
    entries: list[dict[str, Any]],
    start_idx: int,
    tt_results: dict[str, Any],
    force: bool,
    err_code: str,
    err_msg: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for rem in entries[start_idx:]:
        rem_id = str(rem["id"])
        existing_rec = tt_results.get(rem_id)
        if (
            not force
            and isinstance(existing_rec, dict)
            and existing_rec.get("status") == "uploaded"
        ):
            items.append({**existing_rec, "skipped_already_uploaded": True})
        else:
            items.append(
                {
                    "clip_id": rem_id,
                    "status": "deferred_rate_limit",
                    "error_code": err_code or "rate_limit",
                    "error": err_msg or "TikTok rate limit or pending share limit exceeded",
                }
            )
    return items


def publish_tiktok(
    job_dir: Path,
    copy_path: Path,
    clip_id: str | None = None,
    mode: str = "inbox",
    privacy: str = "SELF_ONLY",
    dry_run: bool = False,
    force: bool = False,
    max_uploads: int | None = None,
    poll_status: bool = True,
    include_publish_scope: bool = False,
    oauth_timeout: int = 300,
) -> dict[str, Any]:
    """Push rendered 9:16 clips to TikTok via Content Posting API v2."""
    if mode not in ("inbox", "direct"):
        raise ValueError(f"Invalid TikTok upload mode '{mode}'. Choose 'inbox' or 'direct'.")

    copy_data = read_json(copy_path)
    entries = copy_data.get("clips") or []
    if clip_id:
        entries = [c for c in entries if c.get("id") == clip_id]
    if not entries:
        raise ValueError("No matching clips found in copy.json.")

    results_path = job_dir / "publish_results.json"
    existing = read_json(results_path) if results_path.is_file() else {"youtube": {}, "tiktok": {}}
    tt_results = existing.setdefault("tiktok", {})

    required_scopes = _required_scopes(mode, include_publish_scope=include_publish_scope)
    access_token: str | None = None
    creator_privacy_options: list[str] | None = None
    output_items: list[dict[str, Any]] = []
    uploads_this_run = 0
    rate_limited = False

    for idx, entry in enumerate(entries):
        cid = str(entry["id"])
        existing_record = tt_results.get(cid)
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

        probe = probe_media(video_path)
        video_size = int(video_path.stat().st_size)
        chunk_size, total_chunks = _compute_chunk_plan(video_size)
        caption = _build_tiktok_caption(entry)

        warnings: list[str] = []
        if probe["height"] <= probe["width"]:
            warnings.append(
                f"Video {video_path.name} is not vertical ({probe['width']}x{probe['height']})."
            )

        payload = _build_init_payload(
            mode=mode,
            privacy=privacy,
            caption=caption,
            video_size=video_size,
            chunk_size=chunk_size,
            total_chunks=total_chunks,
        )

        if dry_run:
            output_items.append(
                {
                    "clip_id": cid,
                    "dry_run": True,
                    "mode": mode,
                    "video_path": str(video_path),
                    "size_bytes": video_size,
                    "chunk_size": chunk_size,
                    "total_chunk_count": total_chunks,
                    "probe": probe,
                    "warnings": warnings,
                    "caption": caption,
                    "payload": payload,
                }
            )
            continue

        if access_token is None:
            token_info = _get_valid_access_token(
                required_scopes=required_scopes, oauth_timeout=oauth_timeout
            )
            access_token = str(token_info["access_token"])
            if mode == "direct":
                creator_info = _query_creator_info(access_token)
                creator_privacy_options = [
                    str(opt) for opt in (creator_info.get("privacy_level_options") or [])
                ]

        if creator_privacy_options and privacy not in creator_privacy_options:
            warnings.append(
                f"Requested privacy '{privacy}' not in creator options {creator_privacy_options}."
            )

        init_url = INBOX_INIT_URL if mode == "inbox" else DIRECT_INIT_URL
        init_resp = requests.post(
            init_url,
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            timeout=30,
        )
        try:
            init_body = init_resp.json()
        except ValueError:
            init_body = {}

        err_obj = init_body.get("error") or {}
        err_code = str(err_obj.get("code") or "")
        err_msg = str(err_obj.get("message") or init_resp.text[:300])

        if init_resp.status_code == 429 or err_code in RATE_LIMIT_ERROR_CODES:
            rate_limited = True
            output_items.extend(
                _deferred_rate_items(entries, idx, tt_results, force, err_code, err_msg)
            )
            break

        if init_resp.status_code >= 400 or (err_code and err_code != "ok"):
            raise RuntimeError(
                f"TikTok upload init failed ({init_resp.status_code}, {err_code}): {err_msg}"
            )

        init_data = init_body.get("data") or {}
        publish_id = str(init_data.get("publish_id") or "")
        upload_url = str(init_data.get("upload_url") or "")
        if not publish_id or not upload_url:
            raise RuntimeError(f"TikTok init missing publish_id/upload_url: {init_body}")

        _upload_file_chunks(
            upload_url=upload_url,
            video_path=video_path,
            video_size=video_size,
            chunk_size=chunk_size,
            total_chunks=total_chunks,
        )

        status_data: dict[str, Any] = {}
        tiktok_status = "UPLOADED_CHUNKS"
        fail_reason: str | None = None
        if poll_status:
            status_data = _poll_publish_status(access_token, publish_id)
            if status_data.get("status"):
                tiktok_status = str(status_data["status"])
            if status_data.get("fail_reason"):
                fail_reason = str(status_data["fail_reason"])

        final_status = "failed" if tiktok_status == "FAILED" else "uploaded"
        record: dict[str, Any] = {
            "clip_id": cid,
            "status": final_status,
            "mode": mode,
            "publish_id": publish_id,
            "tiktok_status": tiktok_status,
            "caption": caption,
            "warnings": warnings,
        }
        if mode == "direct":
            record["privacy"] = privacy
        if fail_reason:
            record["fail_reason"] = fail_reason

        if final_status == "uploaded":
            tt_results[cid] = record
            write_json(results_path, existing)
            uploads_this_run += 1
        output_items.append(record)

    return {
        "job_dir": str(job_dir),
        "mode": mode,
        "dry_run": dry_run,
        "rate_limited": rate_limited,
        "results": output_items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Upload rendered clips to TikTok via Content Posting API v2."
    )
    parser.add_argument("--job-dir", default=None, help="Path to job directory (required unless --auth-only).")
    parser.add_argument("--copy", default=None, help="Path to copy.json (defaults to <job-dir>/copy.json).")
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    parser.add_argument(
        "--mode",
        choices=["inbox", "direct"],
        default="inbox",
        help="Upload to creator TikTok Inbox drafts ('inbox', default) or Direct Post ('direct').",
    )
    parser.add_argument(
        "--privacy",
        choices=["SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "PUBLIC_TO_EVERYONE"],
        default="SELF_ONLY",
        help="Privacy level for Direct Post (default: SELF_ONLY).",
    )
    parser.add_argument(
        "--include-publish",
        action="store_true",
        help="Include video.publish scope alongside video.upload during OAuth login.",
    )
    parser.add_argument(
        "--auth-only",
        action="store_true",
        help="Only perform/verify TikTok OAuth login and save secrets/tiktok_token.json.",
    )
    parser.add_argument(
        "--print-auth-url",
        action="store_true",
        help="Generate and print a TikTok OAuth login URL and save pending state without starting a server.",
    )
    parser.add_argument(
        "--exchange-url",
        default=None,
        help="Exchange a redirected TikTok callback URL (or raw authorization code) for tokens.",
    )
    parser.add_argument(
        "--oauth-timeout",
        type=int,
        default=300,
        help="Seconds to wait for local browser OAuth callback (default: 300).",
    )
    parser.add_argument("--force", action="store_true", help="Re-upload clips even if already uploaded.")
    parser.add_argument("--max-uploads", type=int, default=None, help="Maximum uploads to perform in this run.")
    parser.add_argument("--no-poll", action="store_true", help="Skip polling publish/status/fetch after chunk PUTs.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print payload without calling TikTok API.")
    args = parser.parse_args(argv)

    try:
        if args.print_auth_url:
            scopes = _required_scopes(args.mode, include_publish_scope=args.include_publish)
            auth_info = _create_auth_url(_load_client_config(), scopes)
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(line_buffering=True)
            print(f"TIKTOK_OAUTH_LOGIN_URL: {auth_info['auth_url']}", flush=True)
            print(json.dumps(auth_info, indent=2, ensure_ascii=False))
            return 0

        if args.exchange_url:
            token_data = _exchange_callback_input(_load_client_config(), args.exchange_url)
            print(
                json.dumps(
                    {
                        "exchanged": True,
                        "token_file": str(TOKEN_FILE),
                        "open_id": token_data.get("open_id"),
                        "scope": token_data.get("scope"),
                        "expires_at": token_data.get("expires_at"),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.auth_only:
            scopes = _required_scopes(args.mode, include_publish_scope=args.include_publish)
            token_data = _get_valid_access_token(
                required_scopes=scopes, oauth_timeout=args.oauth_timeout
            )
            print(
                json.dumps(
                    {
                        "auth_only": True,
                        "token_file": str(TOKEN_FILE),
                        "open_id": token_data.get("open_id"),
                        "scope": token_data.get("scope"),
                        "expires_at": token_data.get("expires_at"),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if not args.job_dir:
            parser.error("--job-dir is required unless --auth-only is specified.")

        job_dir = Path(args.job_dir).resolve()
        copy_path = Path(args.copy).resolve() if args.copy else (job_dir / "copy.json")

        summary = publish_tiktok(
            job_dir=job_dir,
            copy_path=copy_path,
            clip_id=args.clip_id,
            mode=args.mode,
            privacy=args.privacy,
            dry_run=args.dry_run,
            force=args.force,
            max_uploads=args.max_uploads,
            poll_status=not args.no_poll,
            include_publish_scope=args.include_publish,
            oauth_timeout=args.oauth_timeout,
        )
    except (FileNotFoundError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 3 if summary.get("rate_limited") else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
