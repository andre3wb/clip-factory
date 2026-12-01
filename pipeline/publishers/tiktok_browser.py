"""Semi-automated visible browser helper for TikTok Studio scheduling and draft prep."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from pipeline.common import probe_media, read_json, write_json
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
from pipeline.publishers.tiktok_pack import _format_tiktok_caption

BROWSER_PROFILE_DIR = resolve_browser_profile_dir()
TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=webapp"
TIKTOK_CONTENT_URL_PART = "/tiktokstudio/content"

DEFAULT_SCHEDULE_TIMES = default_schedule_times_str()

MONTH_NAME_TO_NUM = {
    "januar": 1,
    "january": 1,
    "februar": 2,
    "february": 2,
    "märz": 3,
    "maerz": 3,
    "march": 3,
    "april": 4,
    "mai": 5,
    "may": 5,
    "juni": 6,
    "june": 6,
    "juli": 7,
    "july": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "october": 10,
    "november": 11,
    "dezember": 12,
    "december": 12,
}

SCHEDULE_SUBMIT_ALLOWED_LABELS = ("planen", "schedule")

SCHEDULE_CONFIRMED_PHRASES = (
    "dein video wurde geplant",
    "video wurde geplant",
    "veröffentlichung geplant",
    "beiträge verwalten",
    "weiteres video hochladen",
    "your video has been scheduled",
    "video scheduled",
    "manage your posts",
    "upload another video",
)

SCHEDULE_ERROR_PHRASES = (
    "mindestens 15 minuten",
    "at least 15 minutes",
    "ungültige uhrzeit",
    "cannot be scheduled",
    "invalid schedule",
    "maximalen anzahl",
    "maximum number",
)

DRAFT_BUTTON_SELECTORS = (
    'button:has-text("Entwurf speichern")',
    '[role="button"]:has-text("Entwurf speichern")',
    'button:has-text("Als Entwurf speichern")',
    '[role="button"]:has-text("Als Entwurf speichern")',
    'button:has-text("In Entwürfen speichern")',
    '[role="button"]:has-text("In Entwürfen speichern")',
    'button:has-text("Save draft")',
    '[role="button"]:has-text("Save draft")',
    'button[data-e2e*="draft"]',
    '[role="button"][data-e2e*="draft"]',
    'button:has-text("Entwürf")',
    '[role="button"]:has-text("Entwürf")',
    'button:has-text("Entwurf")',
    '[role="button"]:has-text("Entwurf")',
)

MODAL_CONTAINER_SELECTORS = (
    "#react-joyride-portal",
    "[data-floating-ui-portal]",
    '[role="dialog"]',
    ".TUXModal",
)

MODAL_OVERLAY_SELECTORS = (
    ".react-joyride__overlay",
    '#react-joyride-portal [role="alertdialog"]',
    ".TUXModal-overlay",
    '[data-floating-ui-portal] [role="dialog"]',
    ".TUXModal",
    '[role="dialog"]',
)

BENIGN_DISMISS_SELECTORS = (
    'button[data-action="skip"]',
    'button[data-action="close"]',
    'button:has-text("Nicht jetzt")',
    'button:has-text("Not now")',
    'button:has-text("Verstanden")',
    'button:has-text("Got it")',
    'button:has-text("Überspringen")',
    'button:has-text("Skip")',
    'button:has-text("Fertig")',
    'button:has-text("Done")',
    'button:has-text("OK")',
    'button:has-text("Ok")',
    'button:has-text("Weiter")',
    'button:has-text("Next")',
    'button:has-text("Abbrechen")',
    'button:has-text("Cancel")',
    'button:has-text("Schließen")',
    'button:has-text("Close")',
    'button[aria-label="Close"]',
    'button[aria-label="Schließen"]',
)

BENIGN_DISMISS_FORBIDDEN_TERMS = (
    "verwerfen",
    "discard",
    "post",
    "publish",
    "veröffentlichen",
    "delete",
    "löschen",
)

MODAL_CONFIRM_SELECTORS = (
    '[role="dialog"] button:has-text("Entwurf speichern")',
    '[role="dialog"] button:has-text("Als Entwurf speichern")',
    '[role="dialog"] button:has-text("Save draft")',
    '[role="dialog"] button:has-text("Speichern")',
    '[role="dialog"] button:has-text("Save")',
    '.TUXModal button:has-text("Entwurf speichern")',
    '.TUXModal button:has-text("Save draft")',
    '.TUXModal button:has-text("Speichern")',
    '.TUXModal button:has-text("Save")',
)

FORBIDDEN_BUTTON_TERMS = (
    "discard",
    "verwerfen",
    "nicht",
    "don't",
    "post",
    "publish",
    "veröffentlichen",
    "cancel",
    "abbrechen",
)

DRAFT_SAVED_PHRASES = (
    "entwurf gespeichert",
    "in entwürfen gespeichert",
    "als entwurf gespeichert",
    "draft saved",
    "saved to drafts",
)


_flush_log = flush_log


def _launch_context(
    playwright: Any,
    channel: str = "chrome",
    profile_dir: Path | None = None,
) -> Any:
    """Launch persistent Chrome/Edge using unified browser_profile or explicit override."""
    effective_dir = (
        Path(profile_dir)
        if profile_dir is not None
        else (
            BROWSER_PROFILE_DIR
            if BROWSER_PROFILE_DIR != resolve_browser_profile_dir()
            else None
        )
    )
    return launch_browser_context(playwright, channel=channel, profile_dir=effective_dir)


_body_text_lower = body_text_lower


def _is_login_page(page: Any) -> bool:
    """Return True when TikTok Studio appears logged out or redirected to /login."""
    url = (page.url or "").lower()
    if "/login" in url:
        return True
    try:
        if page.locator('input[type="file"]').count() > 0:
            return False
    except Exception:
        pass
    body_text = _body_text_lower(page)
    for phrase in (
        "log in to tiktok",
        "bei tiktok anmelden",
        "mit telefonnummer, e-mail",
        "use qr code",
        "qr-code verwenden",
    ):
        if phrase in body_text:
            return True
    return False


_has_captcha_or_verify = has_captcha_or_verify


def _wait_for_upload_ready(page: Any, timeout_s: int = 300) -> bool:
    """Wait until TikTok Studio upload input is attached and no login/CAPTCHA gate blocks it."""
    deadline = time.monotonic() + max(10, int(timeout_s))
    notified_login = False
    notified_captcha = False

    while True:
        if _has_captcha_or_verify(page):
            if not notified_captcha:
                _flush_log(
                    "TIKTOK_USER_ACTION_REQUIRED: Sicherheitsabfrage/Captcha im offenen Browser-Fenster "
                    "erkannt – bitte direkt selbst lösen."
                )
                notified_captcha = True
        elif _is_login_page(page):
            if not notified_login:
                _flush_log(
                    "TIKTOK_USER_ACTION_REQUIRED: Bitte logge dich im offenen Browser-Fenster bei TikTok ein."
                )
                notified_login = True
        else:
            try:
                if page.locator('input[type="file"]').count() > 0:
                    return True
            except Exception:
                pass

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"TikTok Studio Upload-Seite nach {timeout_s}s nicht bereit (Login/Captcha noch offen)."
            )
        time.sleep(2.0)


def _wait_for_caption_editor(page: Any, upload_timeout: int = 120) -> Any:
    """Wait for the TikTok Studio caption editor after selecting an MP4 file."""
    deadline = time.monotonic() + max(15, int(upload_timeout))
    notified_captcha = False
    selectors = ('div[contenteditable="true"]', ".public-DraftEditor-content")

    while True:
        if _has_captcha_or_verify(page):
            if not notified_captcha:
                _flush_log(
                    "TIKTOK_USER_ACTION_REQUIRED: Sicherheitsabfrage/Captcha während Upload erkannt – "
                    "bitte direkt im offenen Browser-Fenster lösen."
                )
                notified_captcha = True
        else:
            for sel in selectors:
                try:
                    loc = page.locator(sel)
                    if loc.count() > 0 and loc.first.is_visible():
                        return loc.first
                except Exception:
                    continue

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Caption-Editor in TikTok Studio nach {upload_timeout}s nicht erschienen."
            )
        time.sleep(1.5)


def _is_safe_benign_dismiss_label(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    return not any(bad in low for bad in BENIGN_DISMISS_FORBIDDEN_TERMS)


def _dismiss_benign_modals(page: Any) -> bool:
    """Safely dismiss benign TikTok Studio onboarding/consent popups without touching CAPTCHAs."""
    if _has_captcha_or_verify(page):
        return False

    dismissed = False
    for _ in range(6):
        overlay_visible = False
        for ov_sel in MODAL_OVERLAY_SELECTORS:
            try:
                ov = page.locator(ov_sel)
                if ov.count() > 0 and ov.first.is_visible():
                    overlay_visible = True
                    break
            except Exception:
                continue
        if not overlay_visible or _has_captcha_or_verify(page):
            break

        modal_text = ""
        for cont_sel in MODAL_CONTAINER_SELECTORS:
            try:
                cont = page.locator(cont_sel)
                if cont.count() > 0 and cont.first.is_visible():
                    modal_text += " " + (cont.first.inner_text(timeout=1000) or "").lower()
            except Exception:
                continue

        selectors = list(BENIGN_DISMISS_SELECTORS)
        if "inhaltsprüfungen" in modal_text or "content check" in modal_text:
            selectors = [
                'button:has-text("Aktivieren")',
                'button:has-text("Turn on")',
                *selectors,
            ]

        clicked = False
        for cont_sel in MODAL_CONTAINER_SELECTORS:
            if clicked:
                break
            cont_selectors = list(selectors)
            if cont_sel == "#react-joyride-portal":
                cont_selectors.append('button[data-action="primary"]')
            for btn_sel in cont_selectors:
                try:
                    loc = page.locator(f"{cont_sel} {btn_sel}")
                    for i in range(loc.count()):
                        btn = loc.nth(i)
                        if not btn.is_visible() or not btn.is_enabled():
                            continue
                        label = (btn.inner_text(timeout=1000) or "").strip()
                        if _is_safe_benign_dismiss_label(label):
                            btn.scroll_into_view_if_needed()
                            btn.click(timeout=5000)
                            dismissed = True
                            clicked = True
                            time.sleep(0.6)
                            break
                except Exception:
                    continue
                if clicked:
                    break

        if not clicked:
            try:
                page.keyboard.press("Escape")
                dismissed = True
            except Exception:
                pass
            time.sleep(0.6)

    return dismissed


def _fill_caption(page: Any, caption_text: str, upload_timeout: int = 120) -> bool:
    """Click the TikTok Studio caption editor and insert the formatted caption cleanly."""
    editor = _wait_for_caption_editor(page, upload_timeout=upload_timeout)
    _dismiss_benign_modals(page)
    try:
        editor.click(timeout=10000)
    except Exception:
        _dismiss_benign_modals(page)
        editor.click(timeout=10000)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    if caption_text:
        page.keyboard.insert_text(caption_text)
    page.keyboard.press("Escape")
    return True


FORBIDDEN_DRAFT_RE = re.compile(
    r"\b(discard|verwerfen|post|posten|publish|veröffentlichen|cancel|abbrechen|delete|löschen)\b"
)


def _is_safe_draft_label(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    if "nicht " in low or low == "nicht" or "don't" in low:
        return False
    return FORBIDDEN_DRAFT_RE.search(low) is None


def _scroll_to_footer(page: Any) -> None:
    """Scroll TikTok Studio's inner container so the bottom action bar is in view."""
    try:
        post_btn = page.locator('[data-e2e="post_video_button"]').first
        if post_btn.count() > 0:
            post_btn.scroll_into_view_if_needed(timeout=5000)
            return
    except Exception:
        pass
    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass


def _log_visible_buttons_debug(page: Any) -> None:
    """Log non-empty or tagged visible buttons safely for DOM troubleshooting if Save Draft is missing."""
    try:
        items = page.evaluate(
            """() => Array.from(document.querySelectorAll('button, [role="button"]'))
            .filter(el => el.offsetParent !== null || getComputedStyle(el).position === 'fixed')
            .map(el => ({
                tag: el.tagName.toLowerCase(),
                data_e2e: el.getAttribute('data-e2e') || '',
                disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                text: (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 60)
            }))
            .filter(item => item.text.length > 0 || item.data_e2e.length > 0)
            .slice(0, 40)"""
        )
        _flush_log(f"TIKTOK_DEBUG_BUTTONS: {json.dumps(items, ensure_ascii=False)}")
    except Exception as exc:
        _flush_log(f"TIKTOK_DEBUG_BUTTONS_ERR: {exc}")


def _find_save_draft_button(page: Any) -> Any | None:
    """Return an enabled Save-Draft button locator (strictly never Post/Publish)."""
    for sel in DRAFT_BUTTON_SELECTORS:
        try:
            loc = page.locator(sel)
            count = loc.count()
            for i in range(count):
                btn = loc.nth(i)
                d2e = (btn.get_attribute("data-e2e") or "").lower()
                if any(bad in d2e for bad in ("post", "discard", "delete")):
                    continue
                if not btn.is_visible():
                    continue
                label = btn.inner_text(timeout=1000) or ""
                if not _is_safe_draft_label(label):
                    continue
                if btn.is_enabled():
                    return btn
        except Exception:
            continue

    # Sibling footer fallback near [data-e2e="post_video_button"] (strictly gated)
    try:
        post_btn = page.locator('[data-e2e="post_video_button"]').first
        if post_btn.count() > 0:
            for parent_xpath in ("xpath=..", "xpath=../.."):
                footer_btns = post_btn.locator(parent_xpath).locator('button, [role="button"]')
                for i in range(footer_btns.count()):
                    btn = footer_btns.nth(i)
                    d2e = (btn.get_attribute("data-e2e") or "").lower()
                    if any(bad in d2e for bad in ("post", "discard", "delete")):
                        continue
                    if not btn.is_visible() or not btn.is_enabled():
                        continue
                    label = (btn.inner_text(timeout=1000) or "").strip()
                    if not _is_safe_draft_label(label):
                        continue
                    low_label = label.lower()
                    if any(
                        k in low_label
                        for k in ("entwurf", "entwürf", "draft", "speichern", "save")
                    ) or "draft" in d2e or "save" in d2e:
                        return btn
    except Exception:
        pass

    return None


def _confirm_draft_modal_if_present(page: Any) -> bool:
    """Confirm any draft-save confirmation dialog without ever clicking Discard or Post."""
    for sel in MODAL_CONFIRM_SELECTORS:
        try:
            loc = page.locator(sel)
            count = loc.count()
            for i in range(count):
                btn = loc.nth(i)
                if not btn.is_visible() or not btn.is_enabled():
                    continue
                label = (btn.inner_text(timeout=1000) or "").strip()
                if _is_safe_draft_label(label):
                    btn.click(timeout=5000)
                    return True
        except Exception:
            continue
    return False


def _wait_for_draft_saved(page: Any, timeout_s: int = 45) -> bool:
    """Wait until TikTok Studio navigates away from /upload or confirms the draft was saved."""
    deadline = time.monotonic() + max(5, int(timeout_s))
    while True:
        url = (page.url or "").lower()
        if "/upload" not in url and any(
            part in url for part in (TIKTOK_CONTENT_URL_PART, "/posts", "/draft")
        ):
            return True

        body_text = _body_text_lower(page)
        if any(phrase in body_text for phrase in DRAFT_SAVED_PHRASES):
            return True

        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def _wait_for_draft_ready_button(page: Any, upload_timeout: int = 120) -> Any | None:
    """Poll until Save Draft becomes enabled (indicating upload/transcode finished)."""
    deadline = time.monotonic() + max(10, int(upload_timeout))
    while True:
        if _has_captcha_or_verify(page):
            return None
        btn = _find_save_draft_button(page)
        if btn is not None:
            return btn
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.5)


def _parse_schedule_times(raw: str) -> list[tuple[int, int]]:
    """Parse comma/semicolon-separated HH:MM slots aligned to TikTok's 5-minute steps."""
    return parse_schedule_times(raw, minute_step=5)


_parse_schedule_datetime = parse_schedule_datetime


def _collect_occupied_schedule_slots(
    extra_results_paths: list[Path] | None = None,
    jobs_dir: Path | None = None,
) -> set[str]:
    """Collect all 'YYYY-MM-DD HH:MM' TikTok slots already booked across jobs/publish_results.json."""
    return collect_occupied_schedule_slots(
        platform="tiktok",
        extra_results_paths=extra_results_paths,
        jobs_dir=jobs_dir,
    )


def _compute_schedule_slots(
    count: int,
    schedule_times: list[tuple[int, int]],
    *,
    now: datetime | None = None,
    start_after: datetime | None = None,
    occupied: set[str] | None = None,
    min_lead_minutes: int = 20,
    max_days_ahead: int = 30,
    explicit_at: datetime | None = None,
) -> list[datetime]:
    """Assign sequential non-overlapping TikTok schedule slots within TikTok Studio limits."""
    return compute_schedule_slots(
        count,
        schedule_times,
        now=now,
        start_after=start_after,
        occupied=occupied,
        min_lead_minutes=min_lead_minutes,
        max_days_ahead=max_days_ahead,
        minute_step=5,
        explicit_at=explicit_at,
    )


def _is_safe_schedule_submit_label(text: str) -> bool:
    """Return True strictly when submit button reads 'Planen' or 'Schedule'."""
    return (text or "").strip().lower() in SCHEDULE_SUBMIT_ALLOWED_LABELS


def _scroll_schedule_section_center(page: Any) -> None:
    """Scroll postSchedule controls to viewport center so upward popups stay unclipped."""
    try:
        target = page.locator('input[name="postSchedule"][value="schedule"]').first
        if target.count() > 0:
            target.evaluate("el => el.scrollIntoView({block: 'center'})")
            return
    except Exception:
        pass
    _scroll_to_footer(page)


def _is_schedule_radio_checked(page: Any) -> bool:
    try:
        radio = page.locator('input[name="postSchedule"][value="schedule"]').first
        if radio.count() == 0:
            return False
        try:
            if radio.is_checked():
                return True
        except Exception:
            pass
        return (radio.get_attribute("aria-checked") or "").lower() == "true"
    except Exception:
        return False


def _enable_schedule_mode(page: Any) -> None:
    """Select the Zeitplan/Schedule radio and confirm any one-time schedule storage modal."""
    _scroll_schedule_section_center(page)
    if not _is_schedule_radio_checked(page):
        clicked = False
        for loc in (
            page.locator('label:has(input[name="postSchedule"][value="schedule"])').first,
            page.get_by_text("Zeitplan", exact=True).first,
            page.get_by_text("Schedule", exact=True).first,
        ):
            try:
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=10000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            raise RuntimeError("Zeitplan/Schedule-Auswahl in TikTok Studio nicht gefunden.")
        time.sleep(0.8)

    for cont_sel in ('[data-floating-ui-portal] [role="dialog"]', '[role="dialog"]', ".TUXModal"):
        try:
            cont = page.locator(cont_sel)
            for i in range(cont.count()):
                dlg = cont.nth(i)
                if not dlg.is_visible():
                    continue
                dlg_text = (dlg.inner_text(timeout=1000) or "").lower()
                if any(k in dlg_text for k in ("geplante", "planst", "schedule", "scheduled")):
                    allow_btn = dlg.locator('button:has-text("Erlauben"), button:has-text("Allow")').first
                    if allow_btn.count() > 0 and allow_btn.is_visible() and allow_btn.is_enabled():
                        allow_btn.click(timeout=5000)
                        time.sleep(1.0)
                        break
        except Exception:
            continue

    if not _is_schedule_radio_checked(page):
        raise RuntimeError("Zeitplan-Radio ließ sich in TikTok Studio nicht aktivieren.")


def _get_schedule_inputs(page: Any) -> tuple[Any, Any]:
    """Return the visible readonly (time_input, date_input) locators under Zeitplan."""
    deadline = time.monotonic() + 5.0
    while True:
        time_input = None
        date_input = None
        try:
            loc = page.locator('input.TUXTextInputCore-input[readonly], input[readonly]')
            for i in range(loc.count()):
                item = loc.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    val = (item.input_value(timeout=1500) or "").strip()
                except Exception:
                    continue
                if re.fullmatch(r"\d{2}:\d{2}", val) and time_input is None:
                    time_input = item
                elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", val) and date_input is None:
                    date_input = item
        except Exception:
            pass
        if time_input is not None and date_input is not None:
            return time_input, date_input
        if time.monotonic() >= deadline:
            raise RuntimeError("Zeitplan Datums- oder Uhrzeitfeld in TikTok Studio nicht gefunden.")
        time.sleep(0.4)


def _close_schedule_popups(page: Any, fallback_loc: Any | None = None) -> None:
    for heading in ("Wann veröffentlichen", "When to post"):
        try:
            loc = page.get_by_text(heading, exact=True).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=3000)
                return
        except Exception:
            continue
    if fallback_loc is not None:
        try:
            fallback_loc.click(timeout=3000)
            return
        except Exception:
            pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def _read_calendar_month_year(cal: Any) -> tuple[int, int]:
    month_text = (cal.locator(".month-title").first.inner_text(timeout=2000) or "").strip().lower()
    year_text = (cal.locator(".year-title").first.inner_text(timeout=2000) or "").strip()
    month_num = MONTH_NAME_TO_NUM.get(month_text)
    if month_num is None:
        raise RuntimeError(f"Unbekannter Monatsname im TikTok-Kalender: '{month_text}'.")
    return int(year_text), month_num


def _set_schedule_date(page: Any, date_input: Any, target_dt: datetime) -> None:
    """Set the TikTok Studio schedule date input BEFORE setting the time."""
    target_date = target_dt.strftime("%Y-%m-%d")
    if (date_input.input_value(timeout=2000) or "").strip() == target_date:
        return

    date_input.evaluate("el => el.scrollIntoView({block: 'center'})")
    time.sleep(0.2)
    date_input.click(timeout=5000)

    cal = page.locator(".calendar-wrapper").first
    cal.wait_for(state="visible", timeout=5000)

    target_ym = (target_dt.year, target_dt.month)
    for _ in range(12):
        shown_ym = _read_calendar_month_year(cal)
        if shown_ym == target_ym:
            break
        arrows = cal.locator(".month-header-wrapper .arrow")
        if arrows.count() < 2:
            raise RuntimeError("Monats-Pfeile im TikTok-Kalender nicht gefunden.")
        arrow = arrows.nth(1 if shown_ym < target_ym else 0)
        arrow.click(timeout=5000)
        time.sleep(0.35)
        new_ym = _read_calendar_month_year(cal)
        if new_ym == shown_ym:
            raise RuntimeError(
                f"TikTok-Kalender hat Monat nach Klick nicht gewechselt (hängt auf {shown_ym})."
            )
    else:
        raise RuntimeError(
            f"Ziel-Monat {target_ym[0]}-{target_ym[1]:02d} im TikTok-Kalender nicht erreicht."
        )

    day_str = str(target_dt.day)
    valid_days = cal.locator("span.day.valid")
    clicked_day = False
    for i in range(valid_days.count()):
        day_el = valid_days.nth(i)
        try:
            if not day_el.is_visible():
                continue
            if (day_el.inner_text(timeout=1000) or "").strip() == day_str:
                day_el.click(timeout=5000)
                clicked_day = True
                break
        except Exception:
            continue
    if not clicked_day:
        raise RuntimeError(f"Gültiger Kalendertag '{day_str}' für {target_date} nicht gefunden.")

    time.sleep(0.5)
    actual_date = (date_input.input_value(timeout=2000) or "").strip()
    if actual_date != target_date:
        raise RuntimeError(
            f"Kalender-Datum konnte nicht gesetzt werden: erwartet '{target_date}', erhalten '{actual_date}'."
        )


def _select_timepicker_column(picker: Any, side_class: str, target_val: str, *, use_parent: bool) -> None:
    spans = picker.locator(f"span.tiktok-timepicker-option-text.{side_class}")
    for i in range(spans.count()):
        span = spans.nth(i)
        try:
            text = (span.inner_text(timeout=1000) or "").strip()
        except Exception:
            continue
        if text != target_val:
            continue
        classes = (
            span.evaluate(
                "el => ((el.className || '') + ' ' + (el.parentElement ? el.parentElement.className : '')).toLowerCase()"
            )
            or ""
        )
        if "disabled" in classes:
            raise RuntimeError(f"Zeitplan-Option '{target_val}' ({side_class}) ist deaktiviert.")
        target = span.locator("xpath=..") if use_parent else span
        target.evaluate("el => el.scrollIntoView({block: 'center'})")
        time.sleep(0.15)
        target.click(timeout=5000)
        time.sleep(0.35)
        return
    raise RuntimeError(f"Zeitplan-Option '{target_val}' ({side_class}) nicht im Timepicker gefunden.")


def _set_schedule_time(page: Any, time_input: Any, target_dt: datetime) -> None:
    """Set the TikTok Studio schedule time input using TikTok's 5-minute wheel picker."""
    target_time = target_dt.strftime("%H:%M")
    if (time_input.input_value(timeout=2000) or "").strip() == target_time:
        return

    hour_str = f"{target_dt.hour:02d}"
    minute_str = f"{target_dt.minute:02d}"

    for use_parent in (False, True):
        time_input.evaluate("el => el.scrollIntoView({block: 'center'})")
        time.sleep(0.2)
        time_input.click(timeout=5000)

        picker = page.locator(
            ".tiktok-timepicker-time-picker-container:not(.tiktok-timepicker-invisible)"
        ).first
        picker.wait_for(state="visible", timeout=5000)

        _select_timepicker_column(picker, "tiktok-timepicker-left", hour_str, use_parent=use_parent)
        _select_timepicker_column(picker, "tiktok-timepicker-right", minute_str, use_parent=use_parent)
        _close_schedule_popups(page, fallback_loc=time_input)
        time.sleep(0.4)

        actual_time = (time_input.input_value(timeout=2000) or "").strip()
        if actual_time == target_time:
            return

    actual_time = (time_input.input_value(timeout=2000) or "").strip()
    raise RuntimeError(
        f"Uhrzeit konnte nicht gesetzt werden: erwartet '{target_time}', erhalten '{actual_time}'."
    )


def _set_privacy_if_needed(page: Any, privacy: str) -> None:
    """Set TikTok Studio visibility dropdown when 'private' ('Nur ich' / 'Only you') is requested."""
    norm = (privacy or "public").strip().lower()
    if norm not in ("public", "private"):
        raise ValueError(f"Invalid privacy '{privacy}'. Choose 'public' or 'private'.")
    if norm == "public":
        return

    _scroll_schedule_section_center(page)
    trigger = None
    for sel in (
        'button:has-text("Alle")',
        'button:has-text("Everyone")',
        'button:has-text("Freunde")',
        'button:has-text("Friends")',
        'button:has-text("Nur ich")',
        'button:has-text("Only you")',
    ):
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                trigger = loc
                break
        except Exception:
            continue
    if trigger is None:
        raise RuntimeError("Sichtbarkeits-Dropdown ('Wer kann diesen Beitrag sehen') nicht gefunden.")

    current = (trigger.inner_text(timeout=1500) or "").strip().lower()
    if any(k in current for k in ("nur ich", "only you", "private")):
        return

    trigger.click(timeout=5000)
    time.sleep(0.4)
    clicked_opt = False
    for label in ("Nur ich", "Only you", "Private"):
        opt = page.get_by_text(label, exact=True).last
        try:
            if opt.count() > 0 and opt.is_visible():
                opt.click(timeout=5000)
                clicked_opt = True
                break
        except Exception:
            continue
    if not clicked_opt:
        raise RuntimeError("Option 'Nur ich'/'Only you' im Sichtbarkeits-Dropdown nicht gefunden.")

    time.sleep(0.5)
    after = (trigger.inner_text(timeout=1500) or "").strip().lower()
    if not any(k in after for k in ("nur ich", "only you", "private")):
        raise RuntimeError(f"Sichtbarkeit blieb auf '{after}' statt 'Nur ich'.")


def _find_schedule_error(page: Any) -> str | None:
    body_text = _body_text_lower(page)
    for phrase in SCHEDULE_ERROR_PHRASES:
        if phrase in body_text:
            return f"TikTok-Hinweis erkannt: '{phrase}'"
    return None


def _wait_for_schedule_submit_ready(page: Any, upload_timeout: int = 120) -> Any | None:
    """Poll until upload completes and the Planen/Schedule button is visible and enabled."""
    deadline = time.monotonic() + max(10, int(upload_timeout))
    while True:
        if _has_captcha_or_verify(page):
            return None
        body_text = _body_text_lower(page)
        uploading = any(p in body_text for p in ("wird hochgeladen", "uploading..."))
        try:
            btn = page.locator('[data-e2e="post_video_button"]').first
            if not uploading and btn.count() > 0 and btn.is_visible() and btn.is_enabled():
                return btn
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.5)


def _wait_for_schedule_confirmed(page: Any, timeout_s: int = 45) -> tuple[bool, str | None]:
    """Wait until TikTok confirms scheduling, redirects away from /upload, or reports an error."""
    deadline = time.monotonic() + max(5, int(timeout_s))
    while True:
        err = _find_schedule_error(page)
        if err:
            return False, err

        url = (page.url or "").lower()
        if "/upload" not in url and any(
            part in url for part in (TIKTOK_CONTENT_URL_PART, "/posts", "/manage")
        ):
            return True, None

        body_text = _body_text_lower(page)
        if any(phrase in body_text for phrase in SCHEDULE_CONFIRMED_PHRASES):
            return True, None

        if time.monotonic() >= deadline:
            return False, f"Planung wurde innerhalb von {timeout_s}s nicht bestätigt."
        time.sleep(1.0)


def _verify_and_submit_schedule(
    page: Any, target_dt: datetime, upload_timeout: int = 120
) -> tuple[bool, str | None]:
    """Verify all 5 schedule invariants before clicking 'Planen'/'Schedule' and wait confirmation."""
    submit_btn = _wait_for_schedule_submit_ready(page, upload_timeout=upload_timeout)
    if submit_btn is None:
        if _has_captcha_or_verify(page):
            return False, "CAPTCHA oder Sicherheitsprüfung erkannt – Abbruch vor Planen-Klick."
        return False, f"Planen-Button nach {upload_timeout}s nicht bereit."

    _scroll_to_footer(page)
    time.sleep(0.3)

    if _has_captcha_or_verify(page):
        return False, "CAPTCHA oder Sicherheitsprüfung erkannt – Abbruch vor Planen-Klick."
    if not _is_schedule_radio_checked(page):
        return False, "Sicherheitsabbruch: Zeitplan-Radio ist nicht aktiviert."

    time_input, date_input = _get_schedule_inputs(page)
    expected_date = target_dt.strftime("%Y-%m-%d")
    expected_time = target_dt.strftime("%H:%M")
    actual_date = (date_input.input_value(timeout=2000) or "").strip()
    actual_time = (time_input.input_value(timeout=2000) or "").strip()
    if actual_date != expected_date:
        return False, f"Sicherheitsabbruch: Datum '{actual_date}' != erwartet '{expected_date}'."
    if actual_time != expected_time:
        return False, f"Sicherheitsabbruch: Uhrzeit '{actual_time}' != erwartet '{expected_time}'."

    btn_label = (submit_btn.inner_text(timeout=2000) or "").strip()
    if not _is_safe_schedule_submit_label(btn_label):
        return (
            False,
            f"Sicherheitsabbruch: Button zeigt '{btn_label}' statt 'Planen'/'Schedule'.",
        )

    submit_btn.scroll_into_view_if_needed(timeout=5000)
    submit_btn.click(timeout=10000)
    return _wait_for_schedule_confirmed(page, timeout_s=45)


def login_tiktok_browser(
    browser_channel: str = "chrome",
    login_timeout: int = 300,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    """Open a visible browser window so the user can sign into TikTok Studio once."""
    from playwright.sync_api import sync_playwright

    effective_profile = resolve_browser_profile_dir(override=profile_dir)
    with sync_playwright() as p:
        context = _launch_context(p, channel=browser_channel, profile_dir=profile_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            _flush_log(
                "TIKTOK_BROWSER_LOGIN: Bitte logge dich im geöffneten Browser-Fenster bei TikTok ein "
                "(inkl. eventuellem 2FA/Captcha). Sobald TikTok Studio Upload geladen ist, speichert sich "
                "die Session automatisch."
            )
            _wait_for_upload_ready(page, timeout_s=login_timeout)
            return {
                "logged_in": True,
                "profile_dir": str(effective_profile),
                "url": page.url,
            }
        finally:
            context.close()


def publish_tiktok_browser(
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
    privacy: str | None = None,
    allow_overlap: bool = False,
    jobs_dir: Path | None = None,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    """Upload clips via visible TikTok Studio browser and schedule via Zeitplan or save as drafts."""
    pub_cfg = load_publish_config()
    tt_cfg = pub_cfg.get("tiktok") or {}
    eff_action = (action or str(tt_cfg.get("default_action", "schedule"))).strip().lower()
    eff_privacy = (privacy or str(tt_cfg.get("default_privacy", "public"))).strip().lower()
    eff_delay = float(tt_cfg.get("delay_seconds", 6.0)) if delay_seconds is None else float(delay_seconds)
    eff_times = default_schedule_times_str(pub_cfg) if schedule_times is None else schedule_times
    eff_lead = int(pub_cfg.get("min_lead_minutes", 20)) if min_lead_minutes is None else int(min_lead_minutes)

    if eff_action not in ("schedule", "draft", "prepare"):
        raise ValueError(
            f"Invalid browser action '{eff_action}'. Choose 'schedule', 'draft', or 'prepare'."
        )
    if eff_privacy not in ("public", "private"):
        raise ValueError(f"Invalid privacy '{eff_privacy}'. Choose 'public' or 'private'.")

    parsed_times: list[tuple[int, int]] = []
    start_after_dt: datetime | None = None
    explicit_dt: datetime | None = None
    if eff_action == "schedule":
        parsed_times = _parse_schedule_times(eff_times)
        if schedule_start:
            start_after_dt = _parse_schedule_datetime(schedule_start, allow_date_only=True)
        if schedule_at:
            explicit_dt = _parse_schedule_datetime(schedule_at, allow_date_only=False)

    action = eff_action
    norm_privacy = eff_privacy
    delay_seconds = eff_delay
    min_lead_minutes = eff_lead

    copy_data = read_json(copy_path)
    entries = copy_data.get("clips") or []
    if clip_id:
        entries = [c for c in entries if c.get("id") == clip_id]
    if not entries:
        raise ValueError("No matching clips found in copy.json.")

    results_path = job_dir / "publish_results.json"
    existing = read_json(results_path) if results_path.is_file() else {"youtube": {}, "tiktok": {}}
    tt_results = existing.setdefault("tiktok", {})

    output_items: list[dict[str, Any]] = []
    planned_items: list[tuple[int, str, Path, str, list[str], dict[str, Any]]] = []
    uploads_planned = 0

    for entry in entries:
        cid = str(entry["id"])
        existing_rec = tt_results.get(cid)
        if (
            not dry_run
            and not force
            and isinstance(existing_rec, dict)
            and existing_rec.get("status") == "uploaded"
        ):
            output_items.append({**existing_rec, "skipped_already_uploaded": True})
            continue

        if not dry_run and max_uploads is not None and uploads_planned >= max_uploads:
            output_items.append({"clip_id": cid, "status": "deferred_max_uploads"})
            continue

        video_path = job_dir / "clips" / "rendered" / f"{cid}.mp4"
        if not video_path.is_file():
            raise FileNotFoundError(f"Rendered clip not found: {video_path}")

        probe = probe_media(video_path)
        warnings: list[str] = []
        if probe["height"] <= probe["width"]:
            warnings.append(
                f"Video {video_path.name} is not vertical ({probe['width']}x{probe['height']})."
            )
        full_caption, _ = _format_tiktok_caption(entry.get("tiktok") or {})

        planned_items.append((len(output_items), cid, video_path, full_caption, warnings, probe))
        output_items.append({})
        uploads_planned += 1

    slot_by_pos: dict[int, datetime] = {}
    if action == "schedule" and planned_items:
        occupied = (
            set()
            if allow_overlap
            else _collect_occupied_schedule_slots(
                extra_results_paths=[results_path], jobs_dir=jobs_dir
            )
        )
        computed_slots = _compute_schedule_slots(
            len(planned_items),
            parsed_times,
            start_after=start_after_dt,
            occupied=occupied,
            min_lead_minutes=min_lead_minutes,
            explicit_at=explicit_dt,
        )
        for (out_pos, *_), slot_dt in zip(planned_items, computed_slots):
            slot_by_pos[out_pos] = slot_dt

    mode_name = "browser_schedule" if action == "schedule" else "browser_draft"

    if dry_run:
        for out_pos, cid, video_path, full_caption, warnings, probe in planned_items:
            item_out: dict[str, Any] = {
                "clip_id": cid,
                "dry_run": True,
                "mode": mode_name,
                "action": action,
                "video_path": str(video_path),
                "size_bytes": video_path.stat().st_size,
                "probe": probe,
                "warnings": warnings,
                "caption": full_caption,
            }
            if action == "schedule":
                item_out["scheduled_for"] = slot_by_pos[out_pos].strftime("%Y-%m-%d %H:%M")
                item_out["privacy"] = norm_privacy
            output_items[out_pos] = item_out
        return {
            "job_dir": str(job_dir),
            "mode": mode_name,
            "action": action,
            "dry_run": True,
            "needs_manual_action": False,
            "results": output_items,
        }

    if not planned_items:
        return {
            "job_dir": str(job_dir),
            "mode": mode_name,
            "action": action,
            "dry_run": False,
            "needs_manual_action": False,
            "results": output_items,
        }

    from playwright.sync_api import sync_playwright

    needs_manual_action = False
    with sync_playwright() as p:
        context = _launch_context(p, channel=browser_channel, profile_dir=profile_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            for step_idx, (out_pos, cid, video_path, full_caption, warnings, _probe) in enumerate(
                planned_items
            ):
                slot_dt = slot_by_pos.get(out_pos)
                slot_str = slot_dt.strftime("%Y-%m-%d %H:%M") if slot_dt is not None else None
                _flush_log(f"TIKTOK_BROWSER_CLIP: Lade {cid} ({video_path.name}) in TikTok Studio...")
                debug_png = job_dir / "clips" / "qa" / f"{cid}_tiktok_debug.png"
                err_reason: str | None = None
                try:
                    page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
                    _wait_for_upload_ready(page, timeout_s=login_timeout)
                    _dismiss_benign_modals(page)

                    page.locator('input[type="file"]').first.set_input_files(str(video_path))
                    _fill_caption(page, full_caption, upload_timeout=upload_timeout)
                    time.sleep(1.5)

                    saved = False
                    if action == "schedule":
                        assert slot_dt is not None and slot_str is not None
                        _flush_log(
                            f"TIKTOK_BROWSER_SCHEDULE: Plane {cid} für {slot_str} (privacy={norm_privacy})..."
                        )
                        _dismiss_benign_modals(page)
                        _enable_schedule_mode(page)
                        time_input, date_input = _get_schedule_inputs(page)
                        _set_schedule_date(page, date_input, slot_dt)
                        _set_schedule_time(page, time_input, slot_dt)
                        _set_privacy_if_needed(page, norm_privacy)
                        saved, err_reason = _verify_and_submit_schedule(
                            page, slot_dt, upload_timeout=upload_timeout
                        )
                    elif action == "draft":
                        _dismiss_benign_modals(page)
                        _scroll_to_footer(page)
                        draft_btn = _wait_for_draft_ready_button(page, upload_timeout=upload_timeout)
                        if draft_btn is None:
                            _log_visible_buttons_debug(page)
                        if draft_btn is not None and not _has_captcha_or_verify(page):
                            _dismiss_benign_modals(page)
                            draft_btn.scroll_into_view_if_needed()
                            draft_btn.click(timeout=10000)
                            time.sleep(1.0)
                            _confirm_draft_modal_if_present(page)
                            saved = _wait_for_draft_saved(page, timeout_s=45)
                        if not saved:
                            _flush_log(
                                f"TIKTOK_MANUAL_CONFIRM: Bitte prüfe Clip {cid} im offenen Browser-Fenster "
                                "und klicke selbst auf 'Entwurf speichern'."
                            )
                            saved = _wait_for_draft_saved(page, timeout_s=action_timeout)
                    else:
                        _flush_log(
                            f"TIKTOK_MANUAL_CONFIRM: Clip {cid} + Caption sind ausgefüllt – bitte im "
                            "Browser-Fenster prüfen und selbst speichern/planen."
                        )
                        saved = _wait_for_draft_saved(page, timeout_s=action_timeout)

                    if not saved:
                        try:
                            _scroll_to_footer(page)
                            debug_png.parent.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(debug_png), full_page=True)
                        except Exception:
                            pass
                except Exception:
                    try:
                        _scroll_to_footer(page)
                        debug_png.parent.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(debug_png), full_page=True)
                    except Exception:
                        pass
                    raise

                if saved:
                    debug_png.unlink(missing_ok=True)
                    if action == "schedule":
                        record = {
                            "clip_id": cid,
                            "status": "uploaded",
                            "mode": "browser_schedule",
                            "tiktok_status": "SCHEDULED",
                            "scheduled_for": slot_str,
                            "privacy": norm_privacy,
                            "video_file": str(video_path),
                            "caption": full_caption,
                            "warnings": warnings,
                        }
                    else:
                        record = {
                            "clip_id": cid,
                            "status": "uploaded",
                            "mode": "browser_draft",
                            "tiktok_status": "SAVED_AS_DRAFT",
                            "video_file": str(video_path),
                            "caption": full_caption,
                            "warnings": warnings,
                        }
                    tt_results[cid] = record
                    write_json(results_path, existing)
                    output_items[out_pos] = record
                    if step_idx + 1 < len(planned_items) and delay_seconds > 0:
                        time.sleep(float(delay_seconds))
                else:
                    needs_manual_action = True
                    fallback_err = (
                        err_reason
                        or (
                            f"Planung für {cid} ({slot_str}) wurde nicht bestätigt."
                            if action == "schedule"
                            else f"Entwurf für {cid} wurde innerhalb von {action_timeout}s nicht bestätigt."
                        )
                    )
                    output_items[out_pos] = {
                        "clip_id": cid,
                        "status": "needs_manual_action",
                        "mode": mode_name,
                        "error": fallback_err,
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
        "action": action,
        "dry_run": False,
        "needs_manual_action": needs_manual_action,
        "results": output_items,
    }


def main(argv: list[str] | None = None) -> int:
    pub_cfg = load_publish_config()
    tt_cfg = pub_cfg.get("tiktok") or {}
    cfg_times = default_schedule_times_str(pub_cfg)
    cfg_action = str(tt_cfg.get("default_action", "schedule"))
    cfg_privacy = str(tt_cfg.get("default_privacy", "public"))
    cfg_lead = int(pub_cfg.get("min_lead_minutes", 20))
    cfg_delay = float(tt_cfg.get("delay_seconds", 6.0))

    parser = argparse.ArgumentParser(
        description="Semi-automated visible TikTok Studio browser helper (Zeitplan schedule, draft, or prepare)."
    )
    parser.add_argument(
        "--job-dir",
        default=None,
        help="Path to job directory (required unless --login-only).",
    )
    parser.add_argument(
        "--copy",
        default=None,
        help="Path to copy.json (defaults to <job-dir>/copy.json).",
    )
    parser.add_argument("--clip-id", default=None, help="Optional single clip ID.")
    parser.add_argument(
        "--action",
        choices=["schedule", "draft", "prepare"],
        default=cfg_action,
        help=f"Schedule via TikTok Studio Zeitplan ('schedule'), save draft ('draft'), or pre-fill only ('prepare'; default: {cfg_action}).",
    )
    parser.add_argument(
        "--schedule-times",
        default=cfg_times,
        help=f"Comma/semicolon-separated daily HH:MM schedule times (5-minute increments; default: {cfg_times}).",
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
        "--privacy",
        choices=["public", "private"],
        default=cfg_privacy,
        help=f"TikTok visibility setting when scheduling (default: {cfg_privacy}).",
    )
    parser.add_argument(
        "--allow-overlap",
        action="store_true",
        help="Allow assigning slots already recorded in existing publish_results.json files.",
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
        help="Optional browser user-data-dir override (defaults to secrets/browser_profile or legacy tiktok_browser_profile).",
    )
    parser.add_argument(
        "--login-only",
        action="store_true",
        help="Open visible browser to sign into TikTok Studio and save persistent profile.",
    )
    parser.add_argument(
        "--login-timeout",
        type=int,
        default=300,
        help="Seconds to wait for login/upload page readiness (default: 300).",
    )
    parser.add_argument(
        "--upload-timeout",
        type=int,
        default=120,
        help="Seconds to wait for video upload & caption editor (default: 120).",
    )
    parser.add_argument(
        "--action-timeout",
        type=int,
        default=180,
        help="Seconds to wait for manual draft save confirmation if needed (default: 180).",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=cfg_delay,
        help=f"Pause in seconds between clips in a batch (default: {cfg_delay}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Upload/schedule clips again even if already marked uploaded.",
    )
    parser.add_argument(
        "--max-uploads",
        type=int,
        default=None,
        help="Maximum clips to process in this run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate rendered MP4s, compute schedule slots, and print captions without opening a browser.",
    )
    args = parser.parse_args(argv)
    profile_override = Path(args.profile_dir).resolve() if args.profile_dir else None

    try:
        if args.login_only:
            res = login_tiktok_browser(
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

        summary = publish_tiktok_browser(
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
            privacy=args.privacy,
            allow_overlap=args.allow_overlap,
            profile_dir=profile_override,
        )
    except (FileNotFoundError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 4 if summary.get("needs_manual_action") else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
