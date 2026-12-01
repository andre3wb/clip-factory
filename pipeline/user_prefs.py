"""Per-user local onboarding preferences (stored safely outside shareable repo paths)."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

from pipeline.common import (
    PROJECT_ROOT,
    SECRETS_DIR,
    load_caption_presets,
    read_json,
    write_json,
)

USER_PREFS_FILE = SECRETS_DIR / "user_prefs.json"
VALID_PLATFORMS = ("youtube", "tiktok")
VALID_CLIP_COUNT_MODES = ("dynamic", "fixed")
DEFAULT_CAPTION_PRESET = "hormozi_yellow"
_BUILTIN_SCHEDULE_TIMES = ("08:00", "12:00", "16:30")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def valid_caption_presets() -> list[str]:
    """Return all selectable subtitle preset names from presets/captions.json."""
    try:
        presets = load_caption_presets()
    except Exception:
        return [DEFAULT_CAPTION_PRESET]
    if not isinstance(presets, dict):
        return [DEFAULT_CAPTION_PRESET]
    names = [str(k) for k in presets.keys() if not str(k).startswith("_")]
    return names or [DEFAULT_CAPTION_PRESET]


def parse_schedule_times_list(raw: str | list[str] | tuple[str, ...]) -> list[str]:
    """Parse and chronologically sort unique HH:MM daily schedule times."""
    tokens: list[str]
    if isinstance(raw, str):
        tokens = [tok for tok in re.split(r"[,;\s]+", raw.strip()) if tok]
    elif isinstance(raw, (list, tuple)):
        tokens = []
        for item in raw:
            tokens.extend(tok for tok in re.split(r"[,;\s]+", str(item).strip()) if tok)
    else:
        raise ValueError(f"Invalid schedule_times type: {type(raw).__name__}")

    if not tokens:
        raise ValueError("schedule_times must contain at least one HH:MM entry.")

    normalized: list[str] = []
    for tok in tokens:
        match = _TIME_RE.match(tok)
        if not match:
            raise ValueError(f"Invalid schedule time '{tok}'. Expected HH:MM (24h).")
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Out-of-range schedule time '{tok}'. Expected 00:00..23:59.")
        normalized.append(f"{hour:02d}:{minute:02d}")

    return sorted(set(normalized))


def parse_platforms_list(raw: str | list[str] | tuple[str, ...]) -> list[str]:
    """Parse target platforms ('youtube', 'tiktok', or 'none'/empty for local render only)."""
    tokens: list[str]
    if isinstance(raw, str):
        tokens = [tok.strip().lower() for tok in re.split(r"[,;\s]+", raw.strip()) if tok.strip()]
    elif isinstance(raw, (list, tuple)):
        tokens = []
        for item in raw:
            tokens.extend(
                tok.strip().lower()
                for tok in re.split(r"[,;\s]+", str(item).strip())
                if tok.strip()
            )
    else:
        raise ValueError(f"Invalid platforms type: {type(raw).__name__}")

    if not tokens or tokens == ["none"] or tokens == ["local"]:
        return []

    selected: set[str] = set()
    for tok in tokens:
        if tok not in VALID_PLATFORMS:
            raise ValueError(
                f"Unknown platform '{tok}'. Expected one of {VALID_PLATFORMS} or 'none'."
            )
        selected.add(tok)

    return [plat for plat in VALID_PLATFORMS if plat in selected]


def load_user_prefs(prefs_path: Path | None = None) -> dict[str, Any] | None:
    """Load saved per-user preferences JSON dict if present and valid, else None."""
    target = Path(prefs_path) if prefs_path is not None else USER_PREFS_FILE
    if not target.is_file():
        return None
    try:
        data = read_json(target)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _base_schedule_times() -> list[str]:
    """Read default schedule_times from presets/publish.json with built-in fallback."""
    publish_file = PROJECT_ROOT / "presets" / "publish.json"
    if publish_file.is_file():
        try:
            loaded = read_json(publish_file)
            if isinstance(loaded, dict) and loaded.get("schedule_times") is not None:
                return parse_schedule_times_list(loaded["schedule_times"])
        except Exception:
            pass
    return list(_BUILTIN_SCHEDULE_TIMES)


def get_effective_prefs(prefs_path: Path | None = None) -> dict[str, Any]:
    """Return onboarding status plus effective settings merged cleanly over repo defaults."""
    target = Path(prefs_path) if prefs_path is not None else USER_PREFS_FILE
    saved = load_user_prefs(target)

    effective: dict[str, Any] = {
        "schedule_times": _base_schedule_times(),
        "platforms": list(VALID_PLATFORMS),
        "clip_count_mode": "dynamic",
        "fixed_clip_count": None,
        "confirm_before_upload": False,
        "caption_preset": DEFAULT_CAPTION_PRESET,
    }

    if saved is not None:
        if saved.get("schedule_times") is not None:
            try:
                effective["schedule_times"] = parse_schedule_times_list(saved["schedule_times"])
            except ValueError:
                pass
        if "platforms" in saved and saved["platforms"] is not None:
            try:
                effective["platforms"] = parse_platforms_list(saved["platforms"])
            except ValueError:
                pass
        mode = str(saved.get("clip_count_mode") or "").strip().lower()
        if mode in VALID_CLIP_COUNT_MODES:
            raw_count = saved.get("fixed_clip_count")
            if mode == "fixed":
                if (
                    isinstance(raw_count, int)
                    and not isinstance(raw_count, bool)
                    and 1 <= raw_count <= 20
                ):
                    effective["clip_count_mode"] = "fixed"
                    effective["fixed_clip_count"] = raw_count
            else:
                effective["clip_count_mode"] = "dynamic"
                effective["fixed_clip_count"] = None
        if isinstance(saved.get("confirm_before_upload"), bool):
            effective["confirm_before_upload"] = saved["confirm_before_upload"]
        preset = str(saved.get("caption_preset") or "").strip()
        if preset in valid_caption_presets():
            effective["caption_preset"] = preset

    return {
        "configured": bool(saved is not None and saved.get("configured", True)),
        "prefs_path": str(target),
        "effective": effective,
        "saved": saved,
    }


def get_default_caption_preset(prefs_path: Path | None = None) -> str:
    """Return the user's configured default caption preset, or hormozi_yellow fallback."""
    preset = str(get_effective_prefs(prefs_path)["effective"].get("caption_preset") or "")
    return preset if preset in valid_caption_presets() else DEFAULT_CAPTION_PRESET


def save_user_prefs(
    *,
    schedule_times: str | list[str],
    platforms: str | list[str],
    clip_count_mode: str = "dynamic",
    fixed_clip_count: int | None = None,
    confirm_before_upload: bool = False,
    caption_preset: str = DEFAULT_CAPTION_PRESET,
    prefs_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and save local per-user preferences (without writing when dry_run=True)."""
    times = parse_schedule_times_list(schedule_times)
    plats = parse_platforms_list(platforms)

    mode = str(clip_count_mode or "dynamic").strip().lower()
    if mode not in VALID_CLIP_COUNT_MODES:
        raise ValueError(
            f"Invalid clip_count_mode '{clip_count_mode}'. Expected one of {VALID_CLIP_COUNT_MODES}."
        )

    validated_count: int | None = None
    if mode == "fixed":
        if isinstance(fixed_clip_count, bool) or fixed_clip_count is None:
            raise ValueError("fixed_clip_count (1..20) is required when clip_count_mode='fixed'.")
        try:
            count_val = int(fixed_clip_count)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid fixed_clip_count '{fixed_clip_count}'.") from exc
        if not (1 <= count_val <= 20):
            raise ValueError(
                f"fixed_clip_count must be between 1 and 20 (got {count_val})."
            )
        validated_count = count_val

    preset = str(caption_preset or DEFAULT_CAPTION_PRESET).strip()
    allowed_presets = valid_caption_presets()
    if preset not in allowed_presets:
        raise ValueError(
            f"Invalid caption_preset '{preset}'. Valid presets: {allowed_presets}."
        )

    target = Path(prefs_path) if prefs_path is not None else USER_PREFS_FILE
    payload: dict[str, Any] = {
        "schema_version": 1,
        "configured": True,
        "schedule_times": times,
        "platforms": plats,
        "clip_count_mode": mode,
        "fixed_clip_count": validated_count,
        "confirm_before_upload": bool(confirm_before_upload),
        "caption_preset": preset,
        "updated_at": datetime.now().astimezone().replace(microsecond=0).isoformat(),
    }

    if not dry_run:
        write_json(target, payload)

    return {
        "dry_run": bool(dry_run),
        "prefs_path": str(target),
        "prefs": payload,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect or save local per-user Clip Factory onboarding preferences."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--status",
        action="store_true",
        help="Show onboarding status and effective preferences as JSON (default).",
    )
    mode_group.add_argument(
        "--save",
        action="store_true",
        help="Validate and save per-user preferences.",
    )
    parser.add_argument("--schedule-times", default=None, help="Comma-separated HH:MM slots.")
    parser.add_argument(
        "--platforms",
        default=None,
        help="Comma-separated platforms ('youtube,tiktok', 'youtube', 'tiktok', or 'none').",
    )
    parser.add_argument(
        "--clip-count-mode",
        choices=list(VALID_CLIP_COUNT_MODES),
        default=None,
        help="Clip selection volume mode ('dynamic' or 'fixed').",
    )
    parser.add_argument(
        "--fixed-clip-count",
        type=int,
        default=None,
        help="Clip count (1..20) when --clip-count-mode fixed.",
    )
    parser.add_argument(
        "--confirm-before-upload",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Ask before uploading/scheduling in Stage 5.",
    )
    parser.add_argument(
        "--caption-preset",
        default=None,
        help="Default caption preset name from presets/captions.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview saved payload without writing to disk.",
    )
    parser.add_argument(
        "--prefs-file",
        default=None,
        help="Optional override path for user_prefs.json.",
    )
    args = parser.parse_args(argv)

    prefs_path = Path(args.prefs_file) if args.prefs_file else None
    if args.save:
        current = get_effective_prefs(prefs_path)["effective"]
        result = save_user_prefs(
            schedule_times=(
                args.schedule_times if args.schedule_times is not None else current["schedule_times"]
            ),
            platforms=(
                args.platforms if args.platforms is not None else current["platforms"]
            ),
            clip_count_mode=(
                args.clip_count_mode
                if args.clip_count_mode is not None
                else current["clip_count_mode"]
            ),
            fixed_clip_count=(
                args.fixed_clip_count
                if args.fixed_clip_count is not None
                else current["fixed_clip_count"]
            ),
            confirm_before_upload=(
                args.confirm_before_upload
                if args.confirm_before_upload is not None
                else current["confirm_before_upload"]
            ),
            caption_preset=(
                args.caption_preset if args.caption_preset is not None else current["caption_preset"]
            ),
            prefs_path=prefs_path,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    status = get_effective_prefs(prefs_path)
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
