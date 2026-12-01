"""Semi-automated visible Chrome/Edge helper to upload and schedule YouTube Shorts."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from pipeline.common import read_json, write_json
from pipeline.publishers.browser_common import (
    body_text_lower,
    collect_occupied_schedule_slots,
    compute_schedule_slots,
    default_schedule_times_str,
    flush_log,
    has_captcha_or_verify,
    launch_browser_context,
    load_publish_config,
    parse_schedule_datetime,
    parse_schedule_times,
    resolve_browser_profile_dir,
)
from pipeline.publishers.youtube import _prepare_youtube_payload

YOUTUBE_STUDIO_URL = "https://studio.youtube.com"

YOUTUBE_SCHEDULE_ALLOWED_LABELS = (
    "zeitplan",
    "planen",
    "schedule",
    "veröffentlichungszeitpunkt festlegen",
)
YOUTUBE_PRIVATE_ALLOWED_LABELS = ("speichern", "save")

YOUTUBE_DAILY_LIMIT_PHRASES = (
    "tageslimit für uploads erreicht",
    "tägliches upload-limit erreicht",
    "limit für tägliche uploads",
    "daily upload limit reached",
    "reached your daily upload limit",
    "maximum number of videos",
)

YOUTUBE_PRECHECKS_MODAL_PHRASES = (
    "vorabprüfung deiner inhalte läuft noch",
    "vorabprüfung läuft noch",
    "checks are still running",
    "checks haven't finished",
    "still checking your content",
)

YOUTUBE_POST_SUBMIT_PROCESSING_PHRASES = (
    "video wird verarbeitet",
    "video processing",
    "dein video wird am",
    "your video will be set to public",
    "sobald die verarbeitung in standardauflösung",
    "once standard definition (sd) processing",
)

_MONTH_TOKENS_BY_NUM = {
    1: ("jan",),
    2: ("feb",),
    3: ("mär", "maer", "mar"),
    4: ("apr",),
    5: ("mai", "may"),
    6: ("jun",),
    7: ("jul",),
    8: ("aug",),
    9: ("sep",),
    10: ("okt", "oct"),
    11: ("nov",),
    12: ("dez", "dec"),
}

_YT_ID_PATTERNS = (
    re.compile(r"youtu\.be/([A-Za-z0-9_-]{11})"),
    re.compile(r"youtube\.com/shorts/([A-Za-z0-9_-]{11})"),
    re.compile(r"studio\.youtube\.com/video/([A-Za-z0-9_-]{11})"),
    re.compile(r"[?&]v=([A-Za-z0-9_-]{11})"),
)


def _format_youtube_date_for_input(target_dt: datetime, existing_sample: str) -> str:
    """Format target_dt matching the YouTube Studio date input's locale format."""
    sample = (existing_sample or "").strip()
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", sample):
        return target_dt.strftime("%d.%m.%Y")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", sample):
        return target_dt.strftime("%Y-%m-%d")
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", sample):
        return f"{target_dt.month}/{target_dt.day}/{target_dt.year}"
    return f"{target_dt.strftime('%b')} {target_dt.day}, {target_dt.year}"


def _format_youtube_time_for_input(target_dt: datetime, existing_sample: str) -> str:
    """Format target_dt matching 12h (AM/PM) or 24h time input format."""
    sample = (existing_sample or "").strip().lower()
    if "am" in sample or "pm" in sample:
        hour12 = target_dt.hour % 12 or 12
        ampm = "AM" if target_dt.hour < 12 else "PM"
        return f"{hour12}:{target_dt.minute:02d} {ampm}"
    return target_dt.strftime("%H:%M")


def _is_safe_youtube_schedule_label(text: str) -> bool:
    """Allow clicking submit strictly when its label is 'Zeitplan', 'Planen', or 'Schedule'."""
    return (text or "").strip().lower() in YOUTUBE_SCHEDULE_ALLOWED_LABELS


def _is_safe_youtube_private_label(text: str) -> bool:
    """Allow clicking submit strictly when saving private video ('Speichern' or 'Save')."""
    return (text or "").strip().lower() in YOUTUBE_PRIVATE_ALLOWED_LABELS


def _extract_youtube_video_id(url: str) -> str | None:
    """Extract an 11-character YouTube video ID from Shorts, Studio, or watch URLs."""
    text = (url or "").strip()
    if not text:
        return None
    for pat in _YT_ID_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def _parse_youtube_schedule_times(raw: str) -> list[tuple[int, int]]:
    """Parse HH:MM slots aligned to YouTube Studio's 15-minute steps."""
    return parse_schedule_times(raw, minute_step=15)


def _is_youtube_login_page(page: Any) -> bool:
    """Return True when YouTube Studio redirected to Google Sign-In."""
    url = (page.url or "").lower()
    if "accounts.google.com" in url or "/signin" in url:
        return True
    body_text = body_text_lower(page)
    for phrase in (
        "melde dich mit deinem google-konto an",
        "melden sie sich mit ihrem google-konto an",
        "mit ihrem google-konto anmelden",
        "use your google account",
        "choose an account",
    ):
        if phrase in body_text:
            return True
    return False


def _has_daily_upload_limit(page: Any) -> bool:
    """Detect YouTube Studio daily channel upload limit banners cleanly."""
    body_text = body_text_lower(page)
    return any(phrase in body_text for phrase in YOUTUBE_DAILY_LIMIT_PHRASES)


def _is_element_disabled(loc: Any) -> bool:
    try:
        if loc.get_attribute("disabled") is not None:
            return True
        if (loc.get_attribute("aria-disabled") or "").lower() == "true":
            return True
        if not loc.is_enabled():
            return True
    except Exception:
        return True
    return False


def _wait_for_studio_ready(page: Any, timeout_s: int = 300) -> bool:
    """Wait until YouTube Studio dashboard is loaded cleanly and not gated by login/CAPTCHA."""
    deadline = time.monotonic() + max(10, int(timeout_s))
    notified_login = False
    notified_captcha = False

    while True:
        if has_captcha_or_verify(page):
            if not notified_captcha:
                flush_log(
                    "YOUTUBE_USER_ACTION_REQUIRED: Sicherheitsabfrage/Captcha im Browser erkannt – "
                    "bitte direkt selbst lösen."
                )
                notified_captcha = True
        elif _is_youtube_login_page(page):
            if not notified_login:
                flush_log(
                    "YOUTUBE_USER_ACTION_REQUIRED: Bitte logge dich im geöffneten Browser-Fenster "
                    "in YouTube Studio ein."
                )
                notified_login = True
        else:
            url = (page.url or "").lower()
            if "studio.youtube.com" in url:
                for sel in (
                    'ytcp-button:has-text("Erstellen")',
                    'ytcp-button:has-text("Create")',
                    "#create-icon",
                    "#upload-icon",
                ):
                    try:
                        loc = page.locator(sel).first
                        if loc.count() > 0 and loc.is_visible():
                            return True
                    except Exception:
                        continue

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"YouTube Studio nach {timeout_s}s nicht bereit (Login/Captcha noch offen)."
            )
        time.sleep(2.0)


def _open_upload_dialog(page: Any) -> Any:
    """Click Create -> Upload videos in YouTube Studio and return the uploads dialog locator."""
    clicked_create = False
    for sel in (
        'ytcp-button:has-text("Erstellen")',
        'ytcp-button:has-text("Create")',
        "#create-icon",
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=10000)
                clicked_create = True
                break
        except Exception:
            continue
    if not clicked_create:
        raise RuntimeError("YouTube Studio 'Erstellen'/'Create'-Button nicht gefunden.")

    time.sleep(0.8)
    clicked_upload = False
    for sel in (
        "#text-item-0",
        'tp-yt-paper-item:has-text("Videos hochladen")',
        'tp-yt-paper-item:has-text("Upload videos")',
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=10000)
                clicked_upload = True
                break
        except Exception:
            continue
    if not clicked_upload:
        raise RuntimeError("Menüpunkt 'Videos hochladen'/'Upload videos' nicht gefunden.")

    page.locator('ytcp-uploads-dialog input[type="file"]').first.wait_for(
        state="attached", timeout=15000
    )
    return page.locator("ytcp-uploads-dialog").first


def _read_video_id_from_dialog(dialog: Any) -> str | None:
    for sel in (
        'a.ytcp-video-info[href*="youtu"]',
        'span.video-url-fadeable a[href*="youtu"]',
        'a[href*="youtube.com/shorts/"]',
        'a[href*="youtu.be/"]',
    ):
        try:
            loc = dialog.locator(sel).first
            if loc.count() > 0:
                href = loc.get_attribute("href") or ""
                vid = _extract_youtube_video_id(href)
                if vid:
                    return vid
                txt = loc.inner_text(timeout=1000) or ""
                vid = _extract_youtube_video_id(txt)
                if vid:
                    return vid
        except Exception:
            continue
    return None


def _date_trigger_matches(trigger_text: str, target_date_str: str, target_dt: datetime) -> bool:
    txt = (trigger_text or "").strip()
    if not txt:
        return False
    if target_date_str.lower() in txt.lower():
        return True
    year_s = str(target_dt.year)
    if year_s not in txt:
        return False
    day_variants = {str(target_dt.day), f"{target_dt.day:02d}"}
    low = txt.lower()
    has_day = any(re.search(rf"(?<!\d){re.escape(d)}(?!\d)", txt) for d in day_variants)
    num_months = (str(target_dt.month), f"{target_dt.month:02d}")
    alpha_months = (target_dt.strftime("%b").lower(), *_MONTH_TOKENS_BY_NUM.get(target_dt.month, ()))
    has_month = any(
        re.search(rf"(?<!\d){re.escape(m)}(?!\d)", txt) for m in num_months
    ) or any(m in low for m in alpha_months)
    return has_day and has_month


def _set_youtube_schedule_datetime(page: Any, scope: Any, target_dt: datetime) -> tuple[str, str]:
    """Expand Schedule section, set DATE first then TIME, and verify both inputs updated."""
    trigger = scope.locator("#datepicker-trigger").first
    already_expanded = False
    try:
        already_expanded = trigger.count() > 0 and trigger.is_visible()
    except Exception:
        already_expanded = False

    if not already_expanded:
        expanded = False
        for sel in (
            "#second-container-expand-button",
            "#schedule-radio-button",
            'tp-yt-paper-radio-button[name="SCHEDULE"]',
        ):
            try:
                loc = scope.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.scroll_into_view_if_needed(timeout=5000)
                    loc.click(timeout=10000)
                    expanded = True
                    break
            except Exception:
                continue
        if not expanded:
            raise RuntimeError("Zeitplan-Bereich in YouTube Studio nicht gefunden.")

        time.sleep(1.0)

    # 1. DATE FIRST
    trigger = scope.locator("#datepicker-trigger").first
    trigger.wait_for(state="visible", timeout=5000)
    trigger.scroll_into_view_if_needed(timeout=5000)
    trigger.click(timeout=10000)

    dp_input = page.locator("ytcp-date-picker input").first
    dp_input.wait_for(state="visible", timeout=5000)
    existing_date = (dp_input.input_value(timeout=2000) or "").strip()
    target_date_str = _format_youtube_date_for_input(target_dt, existing_date)

    dp_input.click(timeout=5000)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.insert_text(target_date_str)
    page.keyboard.press("Enter")
    time.sleep(0.6)

    actual_trigger_text = (trigger.inner_text(timeout=2000) or "").strip()
    if not _date_trigger_matches(actual_trigger_text, target_date_str, target_dt):
        raise RuntimeError(
            f"YouTube-Datum konnte nicht gesetzt werden: erwartet '{target_date_str}', "
            f"erhalten '{actual_trigger_text}'."
        )

    # 2. TIME SECOND
    time_input = scope.locator("#time-of-day-container input").first
    time_input.wait_for(state="visible", timeout=5000)
    time_input.scroll_into_view_if_needed(timeout=5000)
    existing_time = (time_input.input_value(timeout=2000) or "").strip()
    target_time_str = _format_youtube_time_for_input(target_dt, existing_time)

    time_input.click(timeout=5000)
    time.sleep(0.5)

    picked_item = False
    items = page.locator("tp-yt-paper-item")
    for i in range(items.count()):
        item = items.nth(i)
        try:
            if not item.is_visible():
                continue
            item_text = (item.inner_text(timeout=1000) or "").strip()
            if item_text.lower() == target_time_str.lower():
                item.scroll_into_view_if_needed(timeout=5000)
                item.click(timeout=5000)
                picked_item = True
                break
        except Exception:
            continue

    if not picked_item:
        time_input.click(timeout=5000)
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        page.keyboard.insert_text(target_time_str)
        page.keyboard.press("Enter")
        page.keyboard.press("Tab")

    time.sleep(0.5)
    actual_time = (time_input.input_value(timeout=2000) or "").strip()
    if actual_time.lower() != target_time_str.lower():
        raise RuntimeError(
            f"YouTube-Uhrzeit konnte nicht gesetzt werden: erwartet '{target_time_str}', "
            f"erhalten '{actual_time}'."
        )

    return target_date_str, target_time_str


def _is_visibility_step_visible(dialog: Any) -> bool:
    for sel in (
        "#second-container-expand-button",
        "#schedule-radio-button",
        'tp-yt-paper-radio-button[name="SCHEDULE"]',
        'tp-yt-paper-radio-button[name="PRIVATE"]',
    ):
        try:
            loc = dialog.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _wait_for_upload_finished_and_done_ready(
    page: Any, dialog: Any, upload_timeout: int
) -> tuple[Any | None, bool]:
    """Wait until video upload completes cleanly and #done-button becomes enabled."""
    deadline = time.monotonic() + max(15, int(upload_timeout))
    while True:
        if _has_daily_upload_limit(page):
            return None, True
        if has_captcha_or_verify(page):
            return None, False

        progress_text = ""
        try:
            prog = dialog.locator(".progress-label, ytcp-video-upload-progress").first
            if prog.count() > 0 and prog.is_visible():
                progress_text = (prog.inner_text(timeout=1000) or "").lower()
        except Exception:
            pass
        uploading = any(
            p in progress_text for p in ("wird hochgeladen", "% hochgeladen", "uploading", "% uploaded")
        )

        done_btn = dialog.locator("#done-button").first
        try:
            if not uploading and done_btn.count() > 0 and done_btn.is_visible() and not _is_element_disabled(done_btn):
                return done_btn, False
        except Exception:
            pass

        if time.monotonic() >= deadline:
            return None, False
        time.sleep(1.5)


def _is_upload_wizard_open(dialog: Any) -> bool:
    """Check inner modal elements (never the 0x0 Polymer host ytcp-uploads-dialog)."""
    for sel in ("#done-button", "#next-button", "tp-yt-paper-dialog#dialog"):
        try:
            loc = dialog.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _is_share_dialog_open(page: Any) -> bool:
    """Check inner visible elements of ytcp-video-share-dialog (avoiding 0x0 Polymer host)."""
    for sel in (
        "ytcp-video-share-dialog #close-button",
        "ytcp-video-share-dialog #dialog-title",
        "ytcp-video-share-dialog tp-yt-paper-dialog",
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _find_still_processing_close_button(page: Any) -> Any | None:
    """Locate the visible close button inside an open 'Video wird verarbeitet' modal, if present."""
    if page is None:
        return None

    dialogs = page.locator("ytcp-uploads-still-processing-dialog, tp-yt-paper-dialog")
    try:
        dlg_count = dialogs.count()
    except Exception:
        return None
    if not isinstance(dlg_count, int):
        return None

    blocked_phrases = (
        "upload abbrechen",
        "cancel upload",
        "tageslimit",
        "daily upload limit",
    )
    close_selector = (
        '#close-button, '
        'button:has-text("Schließen"), ytcp-button:has-text("Schließen"), '
        'button:has-text("Close"), ytcp-button:has-text("Close")'
    )

    for i in range(dlg_count):
        dlg = dialogs.nth(i)
        try:
            if not dlg.is_visible():
                continue
            dlg_text = (dlg.inner_text(timeout=1000) or "").lower()
        except Exception:
            continue

        if not any(phrase in dlg_text for phrase in YOUTUBE_POST_SUBMIT_PROCESSING_PHRASES):
            continue
        if any(bad in dlg_text for bad in blocked_phrases):
            continue

        wizard_active = False
        for wiz_sel in ("#done-button", "#next-button"):
            try:
                wiz_loc = dlg.locator(wiz_sel)
                wiz_cnt = wiz_loc.count()
                if isinstance(wiz_cnt, int) and wiz_cnt > 0 and wiz_loc.first.is_visible():
                    wizard_active = True
                    break
            except Exception:
                continue
        if wizard_active:
            continue

        btns = dlg.locator(close_selector)
        try:
            btn_count = btns.count()
        except Exception:
            continue
        if not isinstance(btn_count, int):
            continue

        for j in range(btn_count):
            btn = btns.nth(j)
            try:
                if btn.is_visible():
                    return btn
            except Exception:
                continue

    return None


def _is_still_processing_dialog_open(page: Any) -> bool:
    """Detect YouTube Studio's post-submit 'Video wird verarbeitet' / still-processing modal."""
    for sel in (
        "ytcp-uploads-still-processing-dialog #close-button",
        "ytcp-uploads-still-processing-dialog #dialog-title",
        "ytcp-uploads-still-processing-dialog tp-yt-paper-dialog",
    ):
        try:
            loc = page.locator(sel).first
            cnt = loc.count()
            if isinstance(cnt, int) and cnt > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return _find_still_processing_close_button(page) is not None


def _confirm_prechecks_still_running_dialog(page: Any) -> bool:
    """Confirm YouTube Studio's secondary pre-checks warning modal ('OK') when safe."""
    if page is None:
        return False

    dialogs = page.locator(
        "ytcp-prechecks-warning-dialog, ytcp-confirmation-dialog, tp-yt-paper-dialog"
    )
    try:
        dlg_count = dialogs.count()
    except Exception:
        return False

    blocked_phrases = ("upload abbrechen", "cancel upload", "löschen", "delete", "limit")
    allowed_btn_texts = ("ok", "trotzdem planen", "schedule anyway")
    btn_selector = (
        'button:has-text("OK"), ytcp-button:has-text("OK"), '
        'button:has-text("Trotzdem planen"), ytcp-button:has-text("Trotzdem planen"), '
        'button:has-text("Schedule anyway"), ytcp-button:has-text("Schedule anyway")'
    )

    for i in range(dlg_count):
        dlg = dialogs.nth(i)
        try:
            if not dlg.is_visible():
                continue
            dlg_text = (dlg.inner_text(timeout=1000) or "").lower()
        except Exception:
            continue

        if not any(phrase in dlg_text for phrase in YOUTUBE_PRECHECKS_MODAL_PHRASES):
            continue
        if any(bad in dlg_text for bad in blocked_phrases):
            continue

        btns = dlg.locator(btn_selector)
        try:
            btn_count = btns.count()
        except Exception:
            continue

        for j in range(btn_count):
            btn = btns.nth(j)
            try:
                if not btn.is_visible() or _is_element_disabled(btn):
                    continue
                btn_text = " ".join((btn.inner_text(timeout=1000) or "").split()).lower()
                if btn_text not in allowed_btn_texts:
                    continue
                btn.click(timeout=5000)
                time.sleep(1.5)
                return True
            except Exception:
                continue

    return False


def _wait_for_youtube_submit_confirmed(
    page: Any, dialog: Any, timeout_s: int = 45
) -> tuple[bool, str | None]:
    """Wait strictly until ytcp-video-share-dialog opens or inner upload modal closes without error."""
    deadline = time.monotonic() + max(5, int(timeout_s))
    while True:
        if _has_daily_upload_limit(page):
            return False, "YouTube daily upload limit reached"

        for err_sel in (".error-short", "#error-message"):
            try:
                err_loc = dialog.locator(err_sel)
                for i in range(err_loc.count()):
                    el = err_loc.nth(i)
                    if el.is_visible():
                        msg = (el.inner_text(timeout=1000) or "").strip()
                        if msg:
                            return False, f"YouTube Studio Fehlermeldung: {msg}"
            except Exception:
                continue

        _confirm_prechecks_still_running_dialog(page)

        if _is_share_dialog_open(page) or _is_still_processing_dialog_open(page):
            time.sleep(2.0)
            return True, None

        if not _is_upload_wizard_open(dialog):
            time.sleep(2.0)
            return True, None

        if time.monotonic() >= deadline:
            return (
                False,
                f"YouTube Studio Upload-Dialog blieb nach Klick {timeout_s}s lang offen (nicht bestätigt).",
            )
        time.sleep(1.0)


def _dismiss_hashtag_suggestions(dialog: Any) -> None:
    """Click neutral Details heading inside ytcp-uploads-dialog without pressing Escape (which triggers close)."""
    try:
        hdr = dialog.locator("h1").first
        if hdr.count() > 0 and hdr.is_visible():
            hdr.click(timeout=2000)
    except Exception:
        pass


def _normalize_ws(text: str) -> str:
    return " ".join((text or "").split())


def _matches_expected_text(
    actual: str, expected: str, *, allow_first_line: bool = False
) -> bool:
    norm_actual = _normalize_ws(actual)
    norm_expected = _normalize_ws(expected)
    if not norm_expected:
        return True
    if norm_actual == norm_expected:
        return True
    if allow_first_line:
        first_line = next((ln.strip() for ln in expected.splitlines() if ln.strip()), "")
        norm_first = _normalize_ws(first_line)
        if (
            norm_first
            and norm_first in norm_actual
            and len(norm_actual) >= min(40, len(norm_expected))
        ):
            return True
    return False


def _fill_textbox_verified(
    page: Any,
    dialog: Any,
    textbox: Any,
    expected_text: str,
    field_name: str,
    retries: int = 3,
    *,
    allow_first_line: bool = False,
) -> None:
    """Fill a YouTube Studio contenteditable #textbox and verify via read-back across up to 3 attempts."""
    actual = ""
    for _ in range(max(1, int(retries))):
        if _has_daily_upload_limit(page):
            raise RuntimeError("YouTube daily upload limit reached")
        textbox.scroll_into_view_if_needed(timeout=5000)
        textbox.click(timeout=10000)
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        time.sleep(0.15)
        if expected_text:
            page.keyboard.insert_text(expected_text)
        time.sleep(0.25)
        _dismiss_hashtag_suggestions(dialog)
        time.sleep(0.5)
        try:
            actual = (textbox.inner_text(timeout=2000) or "").strip()
        except Exception:
            actual = ""
        if _matches_expected_text(actual, expected_text, allow_first_line=allow_first_line):
            return
    raise RuntimeError(
        f"YouTube-Feld '{field_name}' konnte nach {retries} Versuchen nicht sicher gesetzt werden "
        f"(erhalten: '{actual[:80]}')."
    )


def _click_done_button(done_btn: Any) -> None:
    """Click the inner native button of #done-button when present, falling back to ytcp-button."""
    inner_done = done_btn.locator("button").first
    try:
        if inner_done.count() > 0 and inner_done.is_visible():
            inner_done.scroll_into_view_if_needed(timeout=5000)
            inner_done.click(timeout=10000)
            time.sleep(1.0)
            return
    except Exception:
        pass
    done_btn.scroll_into_view_if_needed(timeout=5000)
    done_btn.click(timeout=10000)
    time.sleep(1.0)


def _read_video_id_after_submit(page: Any, dialog: Any) -> str | None:
    vid = _read_video_id_from_dialog(dialog)
    if vid:
        return vid
    if _is_share_dialog_open(page):
        return _read_video_id_from_dialog(page.locator("ytcp-video-share-dialog").first)
    return None


def _schedule_text_matches(text: str, target_dt: datetime) -> tuple[bool, bool]:
    """Return (has_date, has_time) matching target_dt against localized YouTube Studio text."""
    has_date = _date_trigger_matches(
        text, target_dt.strftime("%d.%m.%Y"), target_dt
    ) or _date_trigger_matches(text, target_dt.strftime("%Y-%m-%d"), target_dt)
    t24 = target_dt.strftime("%H:%M")
    h12 = target_dt.hour % 12 or 12
    ampm = "am" if target_dt.hour < 12 else "pm"
    t12 = f"{h12}:{target_dt.minute:02d} {ampm}"
    low = (text or "").lower()
    has_time = t24 in low or t12 in low
    return has_date, has_time


def _verify_saved_video_in_studio(
    page: Any,
    video_id: str,
    *,
    action: str,
    expected_title: str,
    expected_description: str,
    target_dt: datetime | None,
    login_timeout: int = 60,
) -> tuple[bool, str | None]:
    """Navigate to /video/<id>/edit after submit and verify Visibility, Schedule, Title, and Description."""
    page.goto(f"{YOUTUBE_STUDIO_URL}/video/{video_id}/edit", wait_until="commit", timeout=60000)
    _wait_for_studio_ready(page, timeout_s=login_timeout)

    deadline = time.monotonic() + 20.0
    vis_loc = page.locator("#visibility-text").first
    title_loc = page.locator("#title-textarea #textbox").first
    edit_draft_btn = page.locator(
        'button:has-text("Entwurf bearbeiten"), button:has-text("Edit draft")'
    ).first
    while True:
        body_low = body_text_lower(page)
        try:
            draft_btn_vis = edit_draft_btn.count() > 0 and edit_draft_btn.is_visible()
        except Exception:
            draft_btn_vis = False
        if (
            draft_btn_vis
            or 'status "entwurf"' in body_low
            or "status „entwurf“" in body_low
            or "status 'entwurf'" in body_low
            or "this video is a draft" in body_low
        ):
            return False, f"Studio zeigt Video {video_id} weiter im Status 'Entwurf'!"

        try:
            if (
                vis_loc.count() > 0
                and vis_loc.is_visible()
                and title_loc.count() > 0
                and title_loc.is_visible()
            ):
                break
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return (
                False,
                f"Studio-Bearbeitungsseite für Video {video_id} (#visibility-text / Titel) nach 20s nicht geladen.",
            )
        time.sleep(0.6)

    time.sleep(0.6)
    vis_text = (vis_loc.inner_text(timeout=3000) or "").strip()
    vis_card = page.locator("ytcp-video-metadata-visibility, #visibility-container").first
    try:
        vis_card_text = (
            (vis_card.inner_text(timeout=3000) or "").strip() if vis_card.count() > 0 else vis_text
        )
    except Exception:
        vis_card_text = vis_text
    saved_title = (title_loc.inner_text(timeout=3000) or "").strip()
    desc_loc = page.locator("#description-textarea #textbox").first
    try:
        saved_desc = (desc_loc.inner_text(timeout=3000) or "").strip() if desc_loc.count() > 0 else ""
    except Exception:
        saved_desc = ""

    low_vis = vis_text.lower()
    if "entwurf" in low_vis or "draft" in low_vis:
        return (
            False,
            f"Studio zeigt Video {video_id} weiter als '{vis_text}' statt geplant/gespeichert.",
        )

    if action == "schedule":
        if "geplant" not in low_vis and "scheduled" not in low_vis:
            return (
                False,
                f"Studio zeigt Sichtbarkeit '{vis_text}' statt 'Geplant'/'Scheduled' für Video {video_id}.",
            )
        if target_dt is not None:
            schedule_source = vis_card_text
            has_date, has_time = _schedule_text_matches(schedule_source, target_dt)
            if not (has_date and has_time) and vis_card.count() > 0:
                try:
                    vis_card.scroll_into_view_if_needed(timeout=5000)
                    vis_card.click(timeout=10000)
                    dp_trigger = page.locator("#datepicker-trigger").first
                    dp_trigger.wait_for(state="visible", timeout=5000)
                    date_txt = (dp_trigger.inner_text(timeout=3000) or "").strip()
                    time_loc = page.locator("#time-of-day-container input").first
                    time_txt = (time_loc.input_value(timeout=3000) or "").strip() if time_loc.count() > 0 else ""
                    schedule_source = f"{date_txt} {time_txt}".strip()
                    has_date, has_time = _schedule_text_matches(schedule_source, target_dt)
                except Exception as exc:
                    return (
                        False,
                        f"Sichtbarkeits-Popup für Video {video_id} konnte Zeitplan nicht lesen: {exc}",
                    )
                finally:
                    try:
                        page.keyboard.press("Escape")
                        time.sleep(0.3)
                    except Exception:
                        pass
            if not has_date:
                return (
                    False,
                    f"Studio-Sichtbarkeitsdatum passt nicht zu {target_dt:%Y-%m-%d}: '{schedule_source}'.",
                )
            if not has_time:
                return (
                    False,
                    f"Studio-Sichtbarkeitsuhrzeit passt nicht zu {target_dt:%H:%M}: '{schedule_source}'.",
                )
    elif action == "private":
        if ("privat" not in low_vis and "private" not in low_vis) or (
            "öffentlich" in low_vis or "public" in low_vis
        ):
            return (
                False,
                f"Studio zeigt Sichtbarkeit '{vis_text}' statt 'Privat'/'Private' für Video {video_id}.",
            )

    if not _matches_expected_text(saved_title, expected_title, allow_first_line=False):
        return (
            False,
            f"Studio-Titel stimmt nicht überein für Video {video_id}: "
            f"erwartet '{expected_title}', gespeichert '{saved_title}'.",
        )

    if expected_description.strip() and not _matches_expected_text(
        saved_desc, expected_description, allow_first_line=True
    ):
        return (
            False,
            f"Studio-Beschreibung stimmt nicht überein für Video {video_id} "
            f"(gespeichert: '{saved_desc[:60]}').",
        )

    return True, None


def _close_share_dialog_if_open(page: Any) -> None:
    """Close post-save share or 'Video wird verarbeitet' modal without gating on 0x0 Polymer hosts."""
    try:
        close_btn = page.locator(
            'ytcp-video-share-dialog #close-button, '
            'ytcp-video-share-dialog ytcp-button:has-text("Schließen"), '
            'ytcp-video-share-dialog ytcp-button:has-text("Close"), '
            'ytcp-uploads-still-processing-dialog #close-button, '
            'ytcp-uploads-still-processing-dialog ytcp-button:has-text("Schließen"), '
            'ytcp-uploads-still-processing-dialog button:has-text("Schließen"), '
            'ytcp-uploads-still-processing-dialog ytcp-button:has-text("Close"), '
            'ytcp-uploads-still-processing-dialog button:has-text("Close")'
        ).first
        if close_btn.count() > 0 and close_btn.is_visible():
            close_btn.click(timeout=5000)
            time.sleep(1.0)
            return
        proc_btn = _find_still_processing_close_button(page)
        if proc_btn is not None:
            proc_btn.click(timeout=5000)
            time.sleep(1.0)
            return
        if _is_share_dialog_open(page):
            page.keyboard.press("Escape")
            time.sleep(1.0)
    except Exception:
        pass


def _open_existing_draft_dialog(page: Any, draft_video_id: str, login_timeout: int) -> Any:
    """Open an existing YouTube Studio draft inside ytcp-uploads-dialog via 'Entwurf bearbeiten'."""
    page.goto(
        f"{YOUTUBE_STUDIO_URL}/video/{draft_video_id}/edit",
        wait_until="commit",
        timeout=60000,
    )
    _wait_for_studio_ready(page, timeout_s=login_timeout)
    edit_btn = page.locator(
        'ytcp-button:has-text("Entwurf bearbeiten"), button:has-text("Entwurf bearbeiten"), '
        'ytcp-button:has-text("Edit draft"), button:has-text("Edit draft")'
    ).first
    edit_btn.wait_for(state="visible", timeout=20000)
    edit_btn.click(timeout=10000)
    time.sleep(2.0)
    return page.locator("ytcp-uploads-dialog").first


def _upload_and_finalize_clip(
    page: Any,
    video_path: Path,
    body: dict[str, Any],
    *,
    action: str,
    slot_dt: datetime | None,
    login_timeout: int,
    upload_timeout: int,
    action_timeout: int,
    resume_draft_id: str | None = None,
) -> dict[str, Any]:
    """Upload one MP4 (or open existing draft) via YouTube Studio wizard and finalize strictly per action."""
    if resume_draft_id:
        dialog = _open_existing_draft_dialog(page, resume_draft_id, login_timeout)
    else:
        page.goto(YOUTUBE_STUDIO_URL, wait_until="commit", timeout=60000)
        _wait_for_studio_ready(page, timeout_s=login_timeout)
        dialog = _open_upload_dialog(page)
        dialog.locator('input[type="file"]').first.set_input_files(str(video_path))

    # Wait for title editor OR daily upload limit banner
    editor_deadline = time.monotonic() + 30.0
    title_box = None
    while True:
        if _has_daily_upload_limit(page):
            return {"daily_limit_reached": True}
        if has_captcha_or_verify(page):
            return {
                "needs_manual_action": True,
                "error": "Sicherheitsabfrage/Captcha beim YouTube-Upload erkannt.",
            }
        cand = dialog.locator("#title-textarea #textbox").first
        try:
            if cand.count() > 0 and cand.is_visible():
                title_box = cand
                break
        except Exception:
            pass
        fallback_cand = dialog.locator("#textbox").first
        try:
            if fallback_cand.count() > 0 and fallback_cand.is_visible():
                title_box = fallback_cand
                break
        except Exception:
            pass
        if time.monotonic() >= editor_deadline:
            raise TimeoutError("YouTube Upload-Details (#textbox) nach 30s nicht erschienen.")
        time.sleep(1.0)

    try:
        # Wait briefly for YouTube's initial filename population into #title-textarea before overwriting
        settle_deadline = time.monotonic() + 8.0
        while time.monotonic() < settle_deadline:
            if _has_daily_upload_limit(page):
                return {"daily_limit_reached": True}
            try:
                if (title_box.inner_text(timeout=1000) or "").strip():
                    break
            except Exception:
                pass
            time.sleep(0.3)
        time.sleep(0.8)

        # Fill Title with read-back verification
        _fill_textbox_verified(
            page,
            dialog,
            title_box,
            body["snippet"]["title"],
            "Titel",
            retries=3,
            allow_first_line=False,
        )

        if _has_daily_upload_limit(page):
            return {"daily_limit_reached": True}

        # Fill Description with read-back verification
        desc_box = dialog.locator("#description-textarea #textbox").first
        if desc_box.count() == 0 or not desc_box.is_visible():
            desc_box = dialog.locator("#textbox").nth(1)
        _fill_textbox_verified(
            page,
            dialog,
            desc_box,
            body["snippet"]["description"],
            "Beschreibung",
            retries=3,
            allow_first_line=True,
        )

        if _has_daily_upload_limit(page):
            return {"daily_limit_reached": True}

        # Not made for kids
        kids_no = dialog.locator('tp-yt-paper-radio-button[name="VIDEO_MADE_FOR_KIDS_NOT_MFK"]').first
        if kids_no.count() > 0 and kids_no.is_visible():
            kids_no.scroll_into_view_if_needed(timeout=5000)
            kids_no.click(timeout=5000)

        # Wait up to 5s for metadata autosave before advancing tabs
        save_deadline = time.monotonic() + 5.0
        while time.monotonic() < save_deadline:
            try:
                hdr_text = (dialog.locator(".header, #dialog-header").first.inner_text(timeout=1000) or "").lower()
                if not any(s in hdr_text for s in ("wird gespeichert", "saving")):
                    break
            except Exception:
                break
            time.sleep(0.4)

        video_id = resume_draft_id or _read_video_id_from_dialog(dialog)

        # Advance through wizard steps until Visibility step is visible
        for _ in range(3):
            if _is_visibility_step_visible(dialog):
                break
            if _has_daily_upload_limit(page):
                return {"daily_limit_reached": True}
            next_btn = dialog.locator("#next-button").first
            if next_btn.count() > 0 and next_btn.is_visible() and not _is_element_disabled(next_btn):
                next_btn.click(timeout=10000)
                time.sleep(1.0)
    except Exception:
        if _has_daily_upload_limit(page):
            return {"daily_limit_reached": True}
        raise

    if _has_daily_upload_limit(page):
        return {"daily_limit_reached": True}
    if not _is_visibility_step_visible(dialog):
        raise RuntimeError("Sichtbarkeits-Schritt im YouTube Upload-Assistenten nicht erreicht.")

    if not video_id:
        video_id = resume_draft_id or _read_video_id_from_dialog(dialog)

    done_btn, hit_limit = _wait_for_upload_finished_and_done_ready(page, dialog, upload_timeout)
    if hit_limit:
        return {"daily_limit_reached": True}
    if done_btn is None:
        return {
            "needs_manual_action": True,
            "video_id": video_id,
            "error": f"YouTube Upload/#done-button nach {upload_timeout}s nicht bereit.",
        }

    if action == "prepare":
        flush_log(
            "YOUTUBE_MANUAL_CONFIRM: Clip & Metadaten sind vorausgefüllt – bitte im offenen "
            "Browser-Fenster prüfen und selbst speichern/planen."
        )
        confirmed, err_msg = _wait_for_youtube_submit_confirmed(page, dialog, timeout_s=action_timeout)
        if not confirmed:
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": err_msg or f"Manuelle Bestätigung innerhalb von {action_timeout}s ausgeblieben.",
            }
        video_id = video_id or _read_video_id_after_submit(page, dialog)
        _close_share_dialog_if_open(page)
        return {"saved": True, "video_id": video_id}

    if action == "private":
        priv_radio = dialog.locator('tp-yt-paper-radio-button[name="PRIVATE"]').first
        priv_radio.scroll_into_view_if_needed(timeout=5000)
        priv_radio.click(timeout=10000)
        time.sleep(0.5)
        if (priv_radio.get_attribute("aria-checked") or "").lower() != "true":
            raise RuntimeError("Privat-Radio ('PRIVATE') ließ sich nicht aktivieren.")
        btn_label = (done_btn.inner_text(timeout=2000) or "").strip()
        if not _is_safe_youtube_private_label(btn_label):
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": f"Sicherheitsabbruch: Button zeigt '{btn_label}' statt 'Speichern'/'Save'.",
            }
        _click_done_button(done_btn)
        confirmed, err_msg = _wait_for_youtube_submit_confirmed(page, dialog, timeout_s=45)
        if not confirmed:
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": err_msg or "Privat-Speicherung in YouTube Studio nicht bestätigt.",
            }
        video_id = video_id or _read_video_id_after_submit(page, dialog)
        _close_share_dialog_if_open(page)
    else:
        # action == "schedule"
        assert slot_dt is not None
        expected_date_str, expected_time_str = _set_youtube_schedule_datetime(page, dialog, slot_dt)
        time.sleep(0.4)

        # 5-point pre-click guard
        if has_captcha_or_verify(page):
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": "CAPTCHA erkannt – Abbruch vor Klick auf Zeitplan.",
            }
        if _has_daily_upload_limit(page):
            return {"daily_limit_reached": True}

        actual_trigger = (dialog.locator("#datepicker-trigger").first.inner_text(timeout=2000) or "").strip()
        if not _date_trigger_matches(actual_trigger, expected_date_str, slot_dt):
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": f"Sicherheitsabbruch: Datum '{actual_trigger}' != erwartet '{expected_date_str}'.",
            }
        actual_time = (dialog.locator("#time-of-day-container input").first.input_value(timeout=2000) or "").strip()
        if actual_time.lower() != expected_time_str.lower():
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": f"Sicherheitsabbruch: Uhrzeit '{actual_time}' != erwartet '{expected_time_str}'.",
            }

        btn_label = (done_btn.inner_text(timeout=2000) or "").strip()
        if not _is_safe_youtube_schedule_label(btn_label):
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": f"Sicherheitsabbruch: Button zeigt '{btn_label}' statt 'Zeitplan'/'Planen'/'Schedule'.",
            }

        _click_done_button(done_btn)
        confirmed, err_msg = _wait_for_youtube_submit_confirmed(page, dialog, timeout_s=45)
        if not confirmed:
            if err_msg == "YouTube daily upload limit reached":
                return {"daily_limit_reached": True}
            return {
                "needs_manual_action": True,
                "video_id": video_id,
                "error": err_msg or f"YouTube-Planung ({expected_date_str} {expected_time_str}) nicht bestätigt.",
            }
        video_id = video_id or _read_video_id_after_submit(page, dialog)
        _close_share_dialog_if_open(page)

    if not video_id:
        return {
            "needs_manual_action": True,
            "error": "Konnte YouTube video_id vor/nach dem Speichern nicht auslesen.",
        }

    ok_studio, reason_studio = _verify_saved_video_in_studio(
        page,
        video_id,
        action=action,
        expected_title=body["snippet"]["title"],
        expected_description=body["snippet"]["description"],
        target_dt=slot_dt,
        login_timeout=login_timeout,
    )
    if not ok_studio:
        return {
            "needs_manual_action": True,
            "video_id": video_id,
            "error": reason_studio,
        }
    return {"saved": True, "video_id": video_id}


def _reschedule_existing_private_video(
    page: Any, video_id: str, target_dt: datetime, login_timeout: int = 300
) -> tuple[bool, str | None]:
    """Schedule an existing strictly-private YouTube Studio video without modifying Public/Scheduled ones."""
    page.goto(f"{YOUTUBE_STUDIO_URL}/video/{video_id}/edit", wait_until="commit", timeout=60000)
    _wait_for_studio_ready(page, timeout_s=login_timeout)
    time.sleep(2.5)

    vis_el = page.locator("#visibility-text").first
    vis_text = (vis_el.inner_text(timeout=5000) or "").strip().lower() if vis_el.count() > 0 else ""
    if any(k in vis_text for k in ("öffentlich", "public", "geplant", "scheduled")):
        return False, f"Übersprungen: Video {video_id} ist bereits '{vis_text}'."
    if vis_text and not any(k in vis_text for k in ("privat", "private", "nicht gelistet", "unlisted")):
        return False, f"Unbekannter Sichtbarkeitsstatus '{vis_text}' für Video {video_id}."

    opener = page.locator('ytcp-video-metadata-visibility, #visibility-button, #visibility-container').first
    opener.click(timeout=10000)
    time.sleep(1.0)

    expected_date_str, expected_time_str = _set_youtube_schedule_datetime(page, page, target_dt)
    if has_captcha_or_verify(page):
        return False, "CAPTCHA erkannt – Abbruch vor Speichern."

    done_btn = page.locator("#save-button").first
    done_btn.click(timeout=10000)
    time.sleep(0.8)

    save_main = page.locator("ytcp-button#save").first
    if save_main.count() > 0 and save_main.is_visible() and not _is_element_disabled(save_main):
        save_main.click(timeout=10000)
        time.sleep(1.5)

    return True, f"Scheduled existing video {video_id} -> {expected_date_str} {expected_time_str}"


def login_youtube_browser(
    browser_channel: str = "chrome",
    login_timeout: int = 300,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    """Open visible Chrome/Edge so the user can sign into YouTube Studio once."""
    from playwright.sync_api import sync_playwright

    effective_profile = resolve_browser_profile_dir(override=profile_dir)
    with sync_playwright() as p:
        context = launch_browser_context(p, channel=browser_channel, profile_dir=profile_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(YOUTUBE_STUDIO_URL, wait_until="commit", timeout=60000)
            flush_log(
                "YOUTUBE_BROWSER_LOGIN: Bitte logge dich im geöffneten Browser-Fenster bei YouTube Studio ein."
            )
            _wait_for_studio_ready(page, timeout_s=login_timeout)
            return {
                "logged_in": True,
                "profile_dir": str(effective_profile),
                "url": page.url,
            }
        finally:
            context.close()


def publish_youtube_browser(
    job_dir: Path,
    copy_path: Path,
    clip_id: str | None = None,
    action: str | None = None,
    browser_channel: str = "chrome",
    dry_run: bool = False,
    force: bool = False,
    max_uploads: int | None = None,
    delay_seconds: float | None = None,
    login_timeout: int = 300,
    upload_timeout: int = 120,
    action_timeout: int = 180,
    schedule_times: str | None = None,
    schedule_start: str | None = None,
    schedule_at: str | None = None,
    min_lead_minutes: int | None = None,
    allow_overlap: bool = False,
    reschedule_existing: bool = False,
    resume_draft_id: str | None = None,
    jobs_dir: Path | None = None,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    """Upload & schedule clips via visible YouTube Studio Chrome/Edge without API quota limits."""
    pub_cfg = load_publish_config()
    yt_cfg = pub_cfg.get("youtube") or {}
    eff_action = (action or str(yt_cfg.get("default_action", "schedule"))).strip().lower()
    eff_delay = float(yt_cfg.get("delay_seconds", 6.0)) if delay_seconds is None else float(delay_seconds)
    eff_times = default_schedule_times_str(pub_cfg) if schedule_times is None else schedule_times
    eff_lead = int(pub_cfg.get("min_lead_minutes", 20)) if min_lead_minutes is None else int(min_lead_minutes)

    if eff_action not in ("schedule", "private", "prepare"):
        raise ValueError(
            f"Invalid YouTube browser action '{eff_action}'. Choose 'schedule', 'private', or 'prepare'."
        )
    if resume_draft_id and not clip_id:
        raise ValueError("--resume-draft-id requires selecting a single clip via --clip-id.")

    parsed_times: list[tuple[int, int]] = []
    start_after_dt: datetime | None = None
    explicit_dt: datetime | None = None
    if eff_action == "schedule":
        parsed_times = _parse_youtube_schedule_times(eff_times)
        if schedule_start:
            start_after_dt = parse_schedule_datetime(schedule_start, allow_date_only=True)
        if schedule_at:
            explicit_dt = parse_schedule_datetime(schedule_at, allow_date_only=False)

    copy_data = read_json(copy_path)
    entries = copy_data.get("clips") or []
    if clip_id:
        entries = [c for c in entries if c.get("id") == clip_id]
    if not entries:
        raise ValueError("No matching clips found in copy.json.")
    if resume_draft_id and len(entries) != 1:
        raise ValueError("--resume-draft-id requires exactly one matching clip.")

    results_path = job_dir / "publish_results.json"
    existing = read_json(results_path) if results_path.is_file() else {"youtube": {}, "tiktok": {}}
    yt_results = existing.setdefault("youtube", {})

    output_items: list[dict[str, Any]] = []
    planned_items: list[tuple[int, str, Path, dict[str, Any], list[str], dict[str, Any], str | None]] = []
    uploads_planned = 0

    for entry in entries:
        cid = str(entry["id"])
        existing_rec = yt_results.get(cid)
        already_uploaded = isinstance(existing_rec, dict) and existing_rec.get("status") == "uploaded"

        can_reschedule = (
            reschedule_existing
            and eff_action == "schedule"
            and already_uploaded
            and existing_rec.get("video_id")
            and not existing_rec.get("scheduled_for")
        )

        if not dry_run and not force and already_uploaded and not can_reschedule:
            output_items.append({**existing_rec, "skipped_already_uploaded": True})
            continue

        if dry_run and not force and already_uploaded and not can_reschedule:
            output_items.append({**existing_rec, "skipped_already_uploaded": True})
            continue

        if not dry_run and max_uploads is not None and uploads_planned >= max_uploads:
            output_items.append({"clip_id": cid, "status": "deferred_max_uploads"})
            continue

        video_path = job_dir / "clips" / "rendered" / f"{cid}.mp4"
        if not video_path.is_file():
            raise FileNotFoundError(f"Rendered clip not found: {video_path}")

        body, warnings, probe = _prepare_youtube_payload(
            clip_copy=entry,
            video_path=video_path,
            privacy="private",
            publish_at=None,
        )
        resched_vid = str(existing_rec["video_id"]) if can_reschedule else None
        planned_items.append((len(output_items), cid, video_path, body, warnings, probe, resched_vid))
        output_items.append({})
        uploads_planned += 1

    slot_by_pos: dict[int, datetime] = {}
    if eff_action == "schedule" and planned_items:
        occupied = (
            set()
            if allow_overlap
            else collect_occupied_schedule_slots(
                platform="youtube", extra_results_paths=[results_path], jobs_dir=jobs_dir
            )
        )
        computed_slots = compute_schedule_slots(
            len(planned_items),
            parsed_times,
            start_after=start_after_dt,
            occupied=occupied,
            min_lead_minutes=eff_lead,
            minute_step=15,
            explicit_at=explicit_dt,
        )
        for (out_pos, *_), slot_dt in zip(planned_items, computed_slots):
            slot_by_pos[out_pos] = slot_dt

    mode_name = f"browser_{eff_action}"

    if dry_run:
        for out_pos, cid, video_path, body, warnings, probe, resched_vid in planned_items:
            item_out: dict[str, Any] = {
                "clip_id": cid,
                "dry_run": True,
                "mode": mode_name,
                "action": eff_action,
                "video_path": str(video_path),
                "size_bytes": video_path.stat().st_size,
                "probe": probe,
                "warnings": warnings,
                "body": body,
            }
            if resched_vid:
                item_out["reschedule_existing_video_id"] = resched_vid
            if eff_action == "schedule":
                item_out["scheduled_for"] = slot_by_pos[out_pos].strftime("%Y-%m-%d %H:%M")
                item_out["privacy"] = "private"
            output_items[out_pos] = item_out
        return {
            "job_dir": str(job_dir),
            "mode": mode_name,
            "action": eff_action,
            "dry_run": True,
            "daily_limit_reached": False,
            "needs_manual_action": False,
            "results": output_items,
        }

    if not planned_items:
        return {
            "job_dir": str(job_dir),
            "mode": mode_name,
            "action": eff_action,
            "dry_run": False,
            "daily_limit_reached": False,
            "needs_manual_action": False,
            "results": output_items,
        }

    from playwright.sync_api import sync_playwright

    daily_limit_reached = False
    needs_manual_action = False
    with sync_playwright() as p:
        context = launch_browser_context(p, channel=browser_channel, profile_dir=profile_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            for step_idx, (
                out_pos,
                cid,
                video_path,
                body,
                warnings,
                _probe,
                resched_vid,
            ) in enumerate(planned_items):
                slot_dt = slot_by_pos.get(out_pos)
                slot_str = slot_dt.strftime("%Y-%m-%d %H:%M") if slot_dt is not None else None
                debug_png = job_dir / "clips" / "qa" / f"{cid}_youtube_debug.png"

                try:
                    if resched_vid:
                        assert slot_dt is not None and slot_str is not None
                        flush_log(
                            f"YOUTUBE_BROWSER_RESCHEDULE: Plane bestehendes Video {cid} ({resched_vid}) "
                            f"für {slot_str}..."
                        )
                        ok, msg = _reschedule_existing_private_video(
                            page, resched_vid, slot_dt, login_timeout=login_timeout
                        )
                        outcome: dict[str, Any] = (
                            {"saved": True, "video_id": resched_vid}
                            if ok
                            else {"needs_manual_action": True, "video_id": resched_vid, "error": msg}
                        )
                    else:
                        msg_extra = f" für {slot_str}" if slot_str else ""
                        flush_log(
                            f"YOUTUBE_BROWSER_CLIP: Lade {cid} ({video_path.name}) in YouTube Studio"
                            f"{msg_extra}..."
                        )
                        outcome = _upload_and_finalize_clip(
                            page,
                            video_path,
                            body,
                            action=eff_action,
                            slot_dt=slot_dt,
                            login_timeout=login_timeout,
                            upload_timeout=upload_timeout,
                            action_timeout=action_timeout,
                            resume_draft_id=resume_draft_id,
                        )
                except Exception:
                    if _has_daily_upload_limit(page):
                        outcome = {"daily_limit_reached": True}
                    else:
                        try:
                            debug_png.parent.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(debug_png), full_page=True)
                        except Exception:
                            pass
                        raise

                if outcome.get("daily_limit_reached"):
                    debug_png.unlink(missing_ok=True)
                    daily_limit_reached = True
                    output_items[out_pos] = {
                        "clip_id": cid,
                        "status": "deferred_daily_limit",
                        "mode": mode_name,
                        "error": "YouTube daily upload limit reached",
                    }
                    for rem_pos, rem_cid, *_ in planned_items[step_idx + 1 :]:
                        output_items[rem_pos] = {
                            "clip_id": rem_cid,
                            "status": "deferred_daily_limit",
                        }
                    break

                if outcome.get("saved"):
                    debug_png.unlink(missing_ok=True)
                    vid = outcome.get("video_id")
                    record: dict[str, Any] = {
                        "clip_id": cid,
                        "status": "uploaded",
                        "mode": mode_name,
                        "privacy": "private",
                        "video_id": vid,
                        "watch_url": f"https://youtube.com/shorts/{vid}" if vid else None,
                        "studio_url": f"https://studio.youtube.com/video/{vid}/edit" if vid else None,
                        "title": body["snippet"]["title"],
                        "warnings": warnings,
                    }
                    if eff_action == "schedule" and slot_str:
                        record["scheduled_for"] = slot_str
                    yt_results[cid] = record
                    write_json(results_path, existing)
                    output_items[out_pos] = record
                    if step_idx + 1 < len(planned_items) and eff_delay > 0:
                        time.sleep(float(eff_delay))
                else:
                    try:
                        debug_png.parent.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(debug_png), full_page=True)
                    except Exception:
                        pass
                    needs_manual_action = True
                    output_items[out_pos] = {
                        "clip_id": cid,
                        "status": "needs_manual_action",
                        "mode": mode_name,
                        "video_id": outcome.get("video_id"),
                        "error": outcome.get("error") or f"YouTube-Abschluss für {cid} fehlgeschlagen.",
                    }
                    for rem_pos, rem_cid, *_ in planned_items[step_idx + 1 :]:
                        output_items[rem_pos] = {
                            "clip_id": rem_cid,
                            "status": "deferred_manual_action",
                        }
                    break
        finally:
            context.close()

    return {
        "job_dir": str(job_dir),
        "mode": mode_name,
        "action": eff_action,
        "dry_run": False,
        "daily_limit_reached": daily_limit_reached,
        "needs_manual_action": needs_manual_action,
        "results": output_items,
    }


def main(argv: list[str] | None = None) -> int:
    pub_cfg = load_publish_config()
    yt_cfg = pub_cfg.get("youtube") or {}
    cfg_times = default_schedule_times_str(pub_cfg)
    cfg_action = str(yt_cfg.get("default_action", "schedule"))
    cfg_lead = int(pub_cfg.get("min_lead_minutes", 20))
    cfg_delay = float(yt_cfg.get("delay_seconds", 6.0))

    parser = argparse.ArgumentParser(
        description="Semi-automated visible YouTube Studio browser uploader & scheduler."
    )
    parser.add_argument("--job-dir", default=None, help="Path to job directory (required unless --login-only).")
    parser.add_argument("--copy", default=None, help="Path to copy.json (defaults to <job-dir>/copy.json).")
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    parser.add_argument(
        "--action",
        choices=["schedule", "private", "prepare"],
        default=cfg_action,
        help=f"Schedule in YouTube Studio ('schedule'), save private ('private'), or pre-fill ('prepare'; default: {cfg_action}).",
    )
    parser.add_argument(
        "--schedule-times",
        default=cfg_times,
        help=f"Comma/semicolon-separated HH:MM schedule times (15-minute increments; default: {cfg_times}).",
    )
    parser.add_argument(
        "--schedule-start",
        default=None,
        help="Optional earliest schedule date/time ('YYYY-MM-DD HH:MM' or 'YYYY-MM-DD').",
    )
    parser.add_argument(
        "--schedule-at",
        default=None,
        help="Optional exact timestamp ('YYYY-MM-DD HH:MM') when scheduling a single clip.",
    )
    parser.add_argument(
        "--min-lead-minutes",
        type=int,
        default=cfg_lead,
        help=f"Minimum minutes in the future before a slot can be booked (default: {cfg_lead}).",
    )
    parser.add_argument(
        "--allow-overlap",
        action="store_true",
        help="Allow assigning YouTube slots already recorded in existing publish_results.json files.",
    )
    parser.add_argument(
        "--reschedule-existing",
        action="store_true",
        help="Also schedule existing strictly-private YouTube Studio videos that lack scheduled_for.",
    )
    parser.add_argument(
        "--resume-draft-id",
        default=None,
        help="Optional existing YouTube draft video ID to open via 'Entwurf bearbeiten' and finalize (requires --clip-id).",
    )
    parser.add_argument(
        "--browser",
        choices=["chrome", "msedge"],
        default="chrome",
        help="Installed system browser to open visibly (default: chrome).",
    )
    parser.add_argument(
        "--profile-dir",
        default=None,
        help="Optional browser user-data-dir override.",
    )
    parser.add_argument(
        "--login-only",
        action="store_true",
        help="Open visible browser to sign into YouTube Studio and save persistent profile.",
    )
    parser.add_argument("--login-timeout", type=int, default=300)
    parser.add_argument("--upload-timeout", type=int, default=120)
    parser.add_argument("--action-timeout", type=int, default=180)
    parser.add_argument("--delay-seconds", type=float, default=cfg_delay)
    parser.add_argument("--force", action="store_true", help="Re-upload clips even if already marked uploaded.")
    parser.add_argument("--max-uploads", type=int, default=None, help="Maximum uploads to run.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print payloads/slots without browser.")
    args = parser.parse_args(argv)
    profile_override = Path(args.profile_dir).resolve() if args.profile_dir else None

    try:
        if args.login_only:
            res = login_youtube_browser(
                browser_channel=args.browser,
                login_timeout=args.login_timeout,
                profile_dir=profile_override,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if not args.job_dir:
            parser.error("--job-dir is required unless --login-only is specified.")

        job_dir = Path(args.job_dir).resolve()
        copy_path = Path(args.copy).resolve() if args.copy else (job_dir / "copy.json")

        summary = publish_youtube_browser(
            job_dir=job_dir,
            copy_path=copy_path,
            clip_id=args.clip_id,
            action=args.action,
            browser_channel=args.browser,
            dry_run=args.dry_run,
            force=args.force,
            max_uploads=args.max_uploads,
            delay_seconds=args.delay_seconds,
            login_timeout=args.login_timeout,
            upload_timeout=args.upload_timeout,
            action_timeout=args.action_timeout,
            schedule_times=args.schedule_times,
            schedule_start=args.schedule_start,
            schedule_at=args.schedule_at,
            min_lead_minutes=args.min_lead_minutes,
            allow_overlap=args.allow_overlap,
            reschedule_existing=args.reschedule_existing,
            resume_draft_id=args.resume_draft_id,
            profile_dir=profile_override,
        )
    except (FileNotFoundError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary.get("daily_limit_reached"):
        return 3
    if summary.get("needs_manual_action"):
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
