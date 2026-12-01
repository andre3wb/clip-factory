"""Shared visible-browser, profile resolution, and slot scheduling helpers."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
import sys
from pathlib import Path
from typing import Any

from pipeline.common import JOBS_DIR, PROJECT_ROOT, SECRETS_DIR, read_json
from pipeline.user_prefs import USER_PREFS_FILE, load_user_prefs

PUBLISH_CONFIG_FILE = PROJECT_ROOT / "presets" / "publish.json"
DEFAULT_SCHEDULE_TIMES_LIST = ["08:00", "12:00", "16:30"]

_DEFAULT_PUBLISH_CONFIG: dict[str, Any] = {
    "schedule_times": list(DEFAULT_SCHEDULE_TIMES_LIST),
    "min_lead_minutes": 20,
    "tiktok": {
        "default_action": "schedule",
        "default_privacy": "public",
        "delay_seconds": 6.0,
    },
    "youtube": {
        "default_action": "schedule",
        "default_privacy": "private",
        "delay_seconds": 6.0,
    },
}


def _extract_schedule_times(raw: Any) -> list[str] | None:
    if isinstance(raw, list):
        times = [str(item).strip() for item in raw if str(item).strip()]
        return times or None
    if isinstance(raw, str) and raw.strip():
        times = [p.strip() for p in re.split(r"[,;]+", raw) if p.strip()]
        return times or None
    return None


def load_publish_config(
    config_path: Path | None = None,
    user_prefs_path: Path | None = None,
) -> dict[str, Any]:
    """Load publishing defaults from presets/publish.json overlaid with local user_prefs."""
    cfg: dict[str, Any] = {
        "schedule_times": list(_DEFAULT_PUBLISH_CONFIG["schedule_times"]),
        "min_lead_minutes": _DEFAULT_PUBLISH_CONFIG["min_lead_minutes"],
        "tiktok": dict(_DEFAULT_PUBLISH_CONFIG["tiktok"]),
        "youtube": dict(_DEFAULT_PUBLISH_CONFIG["youtube"]),
    }
    target = Path(config_path) if config_path is not None else PUBLISH_CONFIG_FILE
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            loaded = None
        if isinstance(loaded, dict):
            parsed_times = _extract_schedule_times(loaded.get("schedule_times"))
            if parsed_times:
                cfg["schedule_times"] = parsed_times

            if loaded.get("min_lead_minutes") is not None:
                try:
                    cfg["min_lead_minutes"] = int(loaded["min_lead_minutes"])
                except (TypeError, ValueError):
                    pass

            for section in ("tiktok", "youtube"):
                sec_val = loaded.get(section)
                if isinstance(sec_val, dict):
                    cfg[section].update(sec_val)

    overlay_path = (
        Path(user_prefs_path)
        if user_prefs_path is not None
        else (USER_PREFS_FILE if config_path is None else None)
    )
    if overlay_path is not None:
        user_prefs = load_user_prefs(overlay_path)
        if isinstance(user_prefs, dict):
            user_times = _extract_schedule_times(user_prefs.get("schedule_times"))
            if user_times:
                cfg["schedule_times"] = user_times

    return cfg


def default_schedule_times_str(config: dict[str, Any] | None = None) -> str:
    """Return configured daily schedule times joined cleanly as comma-separated HH:MM."""
    cfg = config if config is not None else load_publish_config()
    raw = cfg.get("schedule_times")
    if isinstance(raw, list):
        parts = [str(item).strip() for item in raw if str(item).strip()]
        if parts:
            return ",".join(parts)
    elif isinstance(raw, str) and raw.strip():
        return raw.strip()
    return ",".join(DEFAULT_SCHEDULE_TIMES_LIST)


def resolve_browser_profile_dir(
    override: Path | None = None,
    secrets_dir: Path | None = None,
) -> Path:
    """Resolve persistent browser profile directory, migrating cleanly from legacy tiktok_browser_profile."""
    if override is not None:
        return Path(override)
    sdir = Path(secrets_dir) if secrets_dir is not None else SECRETS_DIR
    unified = sdir / "browser_profile"
    if unified.exists():
        return unified
    legacy = sdir / "tiktok_browser_profile"
    if legacy.exists():
        return legacy
    return unified


def flush_log(message: str) -> None:
    """Print immediately with line buffering so background runners stream progress live."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass
    print(message, flush=True)


def launch_browser_context(
    playwright: Any,
    channel: str = "chrome",
    profile_dir: Path | None = None,
) -> Any:
    """Launch a persistent, visible Chrome/Edge browser context without stealth evasion."""
    resolved_dir = resolve_browser_profile_dir(override=profile_dir)
    resolved_dir.mkdir(parents=True, exist_ok=True)
    fallback = "msedge" if channel == "chrome" else "chrome"
    channels = (channel, fallback)
    last_exc: Exception | None = None
    for ch in channels:
        try:
            return playwright.chromium.launch_persistent_context(
                user_data_dir=str(resolved_dir),
                channel=ch,
                headless=False,
                viewport={"width": 1280, "height": 860},
            )
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(
        f"Konnte weder '{channel}' noch '{fallback}' starten: {last_exc}"
    )


def body_text_lower(page: Any) -> str:
    """Return lowercased visible document body text or empty string if unavailable."""
    try:
        return (page.locator("body").inner_text(timeout=2000) or "").lower()
    except Exception:
        return ""


def has_captcha_or_verify(page: Any) -> bool:
    """Detect visible CAPTCHA or security verification gates (never interact with them)."""
    captcha_selectors = (
        "#captcha_container",
        '[id*="captcha"]',
        '[class*="captcha"]',
        'iframe[src*="captcha"]',
        'iframe[src*="recaptcha"]',
        'iframe[src*="verify"]',
        ".g-recaptcha",
        "#captcha-form",
        ".captcha_verify_container",
        '[data-e2e="captcha"]',
    )
    for sel in captcha_selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            continue
    body_text = body_text_lower(page)
    for phrase in (
        "verify to continue",
        "drag the puzzle",
        "sicherheitsüberprüfung",
        "bitte verifizieren",
        "verifizieren, um fortzufahren",
        "confirm you're not a robot",
        "bestätigen sie, dass sie kein roboter",
        "unusual traffic",
        "ungewöhnlicher datenverkehr",
    ):
        if phrase in body_text:
            return True
    return False


def parse_schedule_times(raw: str, *, minute_step: int = 5) -> list[tuple[int, int]]:
    """Parse comma/semicolon-separated HH:MM slots aligned to platform minute increments."""
    if minute_step <= 0:
        raise ValueError("minute_step must be positive.")
    parts = [p.strip() for p in re.split(r"[,;]+", raw or "") if p.strip()]
    if not parts:
        raise ValueError("Schedule times cannot be empty.")

    slots: set[tuple[int, int]] = set()
    for part in parts:
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", part)
        if not match:
            raise ValueError(f"Invalid schedule time '{part}'. Expected HH:MM.")
        hour = int(match.group(1))
        minute = int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Schedule time out of range: '{part}'.")
        if minute % minute_step != 0:
            raise ValueError(
                f"Invalid schedule minute in '{part}': requires {minute_step}-minute increments."
            )
        slots.add((hour, minute))
    return sorted(slots)


def parse_schedule_datetime(raw: str, *, allow_date_only: bool = False) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM' / 'YYYY-MM-DDTHH:MM' (and optionally 'YYYY-MM-DD')."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Schedule datetime string cannot be empty.")
    formats = ["%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"]
    if allow_date_only:
        formats.append("%Y-%m-%d")
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    expected = "YYYY-MM-DD HH:MM (or YYYY-MM-DD)" if allow_date_only else "YYYY-MM-DD HH:MM"
    raise ValueError(f"Invalid schedule datetime '{raw}'. Expected {expected}.")


def collect_occupied_schedule_slots(
    platform: str = "tiktok",
    extra_results_paths: list[Path] | None = None,
    jobs_dir: Path | None = None,
) -> set[str]:
    """Collect 'YYYY-MM-DD HH:MM' slots already booked for a platform across jobs/publish_results.json."""
    occupied: set[str] = set()
    root = Path(jobs_dir) if jobs_dir is not None else JOBS_DIR
    candidate_paths: list[Path] = []
    if root.is_dir():
        candidate_paths.extend(sorted(root.glob("*/publish_results.json")))
    if extra_results_paths:
        for extra in extra_results_paths:
            if extra is not None:
                candidate_paths.append(Path(extra))

    seen: set[Path] = set()
    for path in candidate_paths:
        try:
            resolved = path.resolve()
        except Exception:
            resolved = path
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        try:
            data = read_json(path)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        plat_map = data.get(platform)
        if not isinstance(plat_map, dict):
            continue
        for rec in plat_map.values():
            if not isinstance(rec, dict) or rec.get("status") != "uploaded":
                continue
            slot = rec.get("scheduled_for")
            if isinstance(slot, str) and slot.strip():
                occupied.add(slot.strip())
    return occupied


def compute_schedule_slots(
    count: int,
    schedule_times: list[tuple[int, int]],
    *,
    now: datetime | None = None,
    start_after: datetime | None = None,
    occupied: set[str] | None = None,
    min_lead_minutes: int = 20,
    max_days_ahead: int = 30,
    minute_step: int = 5,
    explicit_at: datetime | None = None,
) -> list[datetime]:
    """Assign sequential non-overlapping future schedule timestamps within limits."""
    if count <= 0:
        return []
    ref_now = now if now is not None else datetime.now()
    earliest = ref_now + timedelta(minutes=int(min_lead_minutes))
    if start_after is not None:
        earliest = max(earliest, start_after)
    latest = ref_now + timedelta(days=int(max_days_ahead))

    if explicit_at is not None:
        if count != 1:
            raise ValueError("--schedule-at can only be used with a single clip.")
        if explicit_at.minute % minute_step != 0:
            raise ValueError(
                f"Invalid schedule minute in '{explicit_at:%Y-%m-%d %H:%M}': "
                f"requires {minute_step}-minute increments."
            )
        if explicit_at < earliest or explicit_at > latest:
            raise ValueError(
                f"--schedule-at '{explicit_at:%Y-%m-%d %H:%M}' must be between "
                f"'{earliest:%Y-%m-%d %H:%M}' and '{latest:%Y-%m-%d %H:%M}'."
            )
        return [explicit_at]

    if not schedule_times:
        raise ValueError("At least one daily schedule time is required.")

    occ = set(occupied or ())
    slots: list[datetime] = []
    base_date = ref_now.date()
    for day_offset in range(max_days_ahead + 1):
        d = base_date + timedelta(days=day_offset)
        for hour, minute in schedule_times:
            candidate = datetime(d.year, d.month, d.day, hour, minute)
            if candidate < earliest or candidate > latest:
                continue
            key = candidate.strftime("%Y-%m-%d %H:%M")
            if key in occ:
                continue
            slots.append(candidate)
            occ.add(key)
            if len(slots) == count:
                return slots

    raise ValueError(
        f"Not enough free schedule slots within {max_days_ahead} days "
        f"(needed {count}, found {len(slots)})."
    )
