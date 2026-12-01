"""Generate dynamic word-highlighted ASS subtitles for vertical shorts."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

from pipeline.common import load_caption_presets, read_json

PUNCT_BREAK_RE = re.compile(r"[.?!,;:\u2026]+$")


def _escape_ass_text(text: str) -> str:
    """Sanitize spoken text so it cannot trigger ASS override tags."""
    cleaned = text.replace("\\", "/").replace("{", "(").replace("}", ")")
    return cleaned.strip()


def _format_ass_time(seconds: float) -> str:
    """Format seconds as ASS timestamp H:MM:SS.cc."""
    total_cs = max(0, int(round(seconds * 100)))
    hours, rem = divmod(total_cs, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _group_words_into_chunks(
    words: list[dict[str, Any]],
    max_words: int,
    max_chars: int,
    uppercase: bool,
) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    char_count = 0

    for raw in words:
        token = _escape_ass_text(str(raw.get("word", "")))
        if not token:
            continue
        display_word = token.upper() if uppercase else token
        start = float(raw["start"])
        end = max(start + 0.06, float(raw["end"]))
        item = {"start": start, "end": end, "text": display_word, "raw": token}

        if current:
            gap = start - current[-1]["end"]
            would_exceed_words = len(current) >= max_words
            would_exceed_chars = (char_count + 1 + len(display_word)) > max_chars
            if gap > 0.35 or would_exceed_words or would_exceed_chars:
                chunks.append(current)
                current = []
                char_count = 0

        current.append(item)
        char_count += (1 if char_count else 0) + len(display_word)

        if PUNCT_BREAK_RE.search(token):
            chunks.append(current)
            current = []
            char_count = 0

    if current:
        chunks.append(current)
    return chunks


def _tokenize_headline(text: str, uppercase: bool = False) -> tuple[list[tuple[str, bool]], bool]:
    """Parse headline words with optional *accent* spans and strip stray asterisks."""
    cleaned = " ".join(_escape_ass_text(str(text or "")).split())
    if not cleaned:
        return [], False

    star_indices = [idx for idx, ch in enumerate(cleaned) if ch == "*"]
    accent_ranges: list[tuple[int, int]] = []
    for k in range(0, len(star_indices) - 1, 2):
        s_idx, e_idx = star_indices[k], star_indices[k + 1]
        if cleaned[s_idx + 1 : e_idx].strip():
            accent_ranges.append((s_idx, e_idx))

    tokens: list[tuple[str, bool]] = []
    has_explicit_accent = False
    cur_chars: list[str] = []
    cur_accent = False

    def _in_accent(pos: int) -> bool:
        return any(s_idx < pos < e_idx for s_idx, e_idx in accent_ranges)

    for idx, ch in enumerate(cleaned):
        if ch == "*":
            continue
        if ch.isspace():
            if cur_chars:
                word = "".join(cur_chars)
                tokens.append((word.upper() if uppercase else word, cur_accent))
                if cur_accent:
                    has_explicit_accent = True
                cur_chars = []
                cur_accent = False
        else:
            cur_chars.append(ch)
            if _in_accent(idx):
                cur_accent = True

    if cur_chars:
        word = "".join(cur_chars)
        tokens.append((word.upper() if uppercase else word, cur_accent))
        if cur_accent:
            has_explicit_accent = True

    return tokens, has_explicit_accent


def _wrap_headline_tokens(
    tokens: list[tuple[str, bool]], max_chars: int
) -> list[list[tuple[str, bool]]]:
    """Wrap tokenized headline words into balanced lines measured by visible text length."""
    if not tokens:
        return []
    total_len = sum(len(w) for w, _ in tokens) + len(tokens) - 1
    if total_len <= max_chars or len(tokens) == 1:
        return [tokens]

    best_split: tuple[int, list[tuple[str, bool]], list[tuple[str, bool]]] | None = None
    for i in range(1, len(tokens)):
        left = tokens[:i]
        right = tokens[i:]
        len_l = sum(len(w) for w, _ in left) + len(left) - 1
        len_r = sum(len(w) for w, _ in right) + len(right) - 1
        if len_l <= max_chars and len_r <= max_chars:
            diff = abs(len_l - len_r)
            if best_split is None or diff < best_split[0]:
                best_split = (diff, left, right)

    if best_split is not None:
        return [best_split[1], best_split[2]]

    lines: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    cur_len = 0
    for word, is_accent in tokens:
        add_len = len(word) + (1 if current else 0)
        if current and cur_len + add_len > max_chars:
            lines.append(current)
            current = [(word, is_accent)]
            cur_len = len(word)
        else:
            current.append((word, is_accent))
            cur_len += add_len
    if current:
        lines.append(current)
    return lines


def _wrap_headline(text: str, max_chars: int) -> str:
    """Wrap headline text into balanced lines using plain visible text."""
    tokens, _ = _tokenize_headline(text, uppercase=False)
    lines = _wrap_headline_tokens(tokens, max_chars)
    return "\\N".join(" ".join(word for word, _ in line) for line in lines)


def _format_headline_ass(
    text: str,
    max_chars: int,
    uppercase: bool,
    primary_color: str,
    accent_color: str,
) -> str:
    """Format wrapped headline lines with ASS color overrides for highlighted spans."""
    tokens, has_explicit = _tokenize_headline(text, uppercase=uppercase)
    lines = _wrap_headline_tokens(tokens, max_chars)
    if not lines:
        return ""

    use_accent = accent_color.upper() != primary_color.upper()
    if use_accent and not has_explicit:
        if len(lines) >= 2:
            lines[-1] = [(w, True) for w, _ in lines[-1]]
        elif len(lines[0]) >= 2:
            last_word, _ = lines[0][-1]
            lines[0][-1] = (last_word, True)

    formatted_lines: list[str] = []
    for line in lines:
        if not use_accent:
            formatted_lines.append(" ".join(w for w, _ in line))
            continue

        segments: list[str] = []
        run_words: list[str] = []
        run_is_accent: bool | None = None

        def _flush_run() -> None:
            if not run_words:
                return
            joined = " ".join(run_words)
            if run_is_accent:
                segments.append(f"{{\\c{accent_color}&}}{joined}{{\\c{primary_color}&}}")
            else:
                segments.append(joined)

        for word, is_accent in line:
            if run_is_accent is None or is_accent == run_is_accent:
                run_words.append(word)
                run_is_accent = is_accent
            else:
                _flush_run()
                run_words = [word]
                run_is_accent = is_accent
        _flush_run()
        formatted_lines.append(" ".join(segments))

    return "\\N".join(formatted_lines)


def build_ass_from_words(
    words: list[dict[str, Any]],
    preset_name: str = "hormozi_yellow",
    output_path: Path | None = None,
    headline: str | None = None,
    headline_duration: float | None = None,
    clip_duration: float | None = None,
    layout: str = "center_crop",
) -> str:
    """Build an ASS subtitle script with per-word highlights and optional top headline."""
    all_presets = load_caption_presets()
    valid_presets = {k: v for k, v in all_presets.items() if not k.startswith("_")}
    if preset_name not in valid_presets:
        raise ValueError(
            f"Unknown caption preset '{preset_name}'. Available: {list(valid_presets)}"
        )
    p = valid_presets[preset_name]
    hl_cfg = all_presets.get("_headline") or {}

    chunks = _group_words_into_chunks(
        words=words or [],
        max_words=int(p.get("max_words_per_chunk", 3)),
        max_chars=int(p.get("max_chars_per_chunk", 22)),
        uppercase=bool(p.get("uppercase", True)),
    )

    primary = str(p.get("primary_color", "&H00FFFFFF"))
    highlight = str(p.get("highlight_color", "&H0000D7FF"))
    outline_col = str(p.get("outline_color", "&H00000000"))
    back_col = str(p.get("back_color", "&H80000000"))
    scale = int(p.get("highlight_scale", 108))

    hl_font = str(hl_cfg.get("font") or p.get("font", "Arial"))
    hl_font_size = int(hl_cfg.get("font_size") or 68)
    hl_bold = int(hl_cfg["bold"]) if hl_cfg.get("bold") is not None else int(p.get("bold", -1))
    hl_primary = str(hl_cfg.get("primary_color") or "&H00FFFFFF")
    hl_accent = str(hl_cfg.get("accent_color") or highlight)
    hl_border_style = int(hl_cfg.get("border_style", 1))
    hl_outline_col = (
        str(hl_cfg.get("box_color") or "&H18000000")
        if hl_border_style == 3
        else str(hl_cfg.get("outline_color") or outline_col)
    )
    hl_back_col = str(hl_cfg.get("back_color") or back_col)
    hl_outline = (
        int(hl_cfg["outline"])
        if hl_cfg.get("outline") is not None
        else max(6, int(p.get("outline", 6)))
    )
    hl_shadow = (
        int(hl_cfg["shadow"])
        if hl_cfg.get("shadow") is not None
        else max(2, int(p.get("shadow", 2)))
    )
    hl_uppercase = (
        bool(hl_cfg["uppercase"])
        if hl_cfg.get("uppercase") is not None
        else bool(p.get("uppercase", True))
    )
    hl_max_chars = (
        int(hl_cfg.get("max_chars_per_line_upper", 20))
        if hl_uppercase
        else int(hl_cfg.get("max_chars_per_line", 24))
    )
    hl_margin_v = int(
        hl_cfg.get("margin_v_blur_bg", 390)
        if layout == "blur_bg"
        else hl_cfg.get("margin_v_default", 210)
    )
    hl_alignment = int(hl_cfg.get("alignment", 8))
    hl_margin_l = int(hl_cfg.get("margin_l", 60))
    hl_margin_r = int(hl_cfg.get("margin_r", 60))

    hl_style_line = (
        f"Style: Headline,{hl_font},{hl_font_size},"
        f"{hl_primary},{hl_accent},"
        f"{hl_outline_col},{hl_back_col},"
        f"{hl_bold},0,0,0,100,100,0,0,{hl_border_style},"
        f"{hl_outline},{hl_shadow},"
        f"{hl_alignment},{hl_margin_l},"
        f"{hl_margin_r},{hl_margin_v},1"
    )

    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            "PlayResX: 1080",
            "PlayResY: 1920",
            "ScaledBorderAndShadow: yes",
            "WrapStyle: 2",
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
                "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                "Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            (
                f"Style: Default,{p.get('font', 'Arial')},{int(p.get('font_size', 78))},"
                f"{primary},{highlight},{outline_col},{back_col},"
                f"{int(p.get('bold', -1))},0,0,0,100,100,0,0,1,"
                f"{int(p.get('outline', 6))},{int(p.get('shadow', 2))},"
                f"{int(p.get('alignment', 2))},{int(p.get('margin_l', 80))},"
                f"{int(p.get('margin_r', 140))},{int(p.get('margin_v', 420))},1"
            ),
            hl_style_line,
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    events: list[str] = []
    last_event_end = 0.0

    for chunk in chunks:
        for idx, active in enumerate(chunk):
            ev_start = max(last_event_end, active["start"])
            if idx + 1 < len(chunk):
                next_start = chunk[idx + 1]["start"]
                if next_start - active["end"] <= 0.15:
                    ev_end = max(ev_start + 0.04, next_start)
                else:
                    ev_end = max(ev_start + 0.04, active["end"])
            else:
                ev_end = max(ev_start + 0.06, active["end"])

            last_event_end = ev_end

            parts: list[str] = []
            for j, item in enumerate(chunk):
                if j == idx:
                    parts.append(
                        f"{{\\c{highlight}&\\fscx{scale}\\fscy{scale}}}"
                        f"{item['text']}"
                        f"{{\\c{primary}&\\fscx100\\fscy100}}"
                    )
                else:
                    parts.append(item["text"])

            line_text = " ".join(parts)
            events.append(
                f"Dialogue: 0,{_format_ass_time(ev_start)},{_format_ass_time(ev_end)},"
                f"Default,,0,0,0,,{line_text}"
            )

    wrapped_hl = (
        _format_headline_ass(
            headline,
            max_chars=hl_max_chars,
            uppercase=hl_uppercase,
            primary_color=hl_primary,
            accent_color=hl_accent,
        )
        if headline
        else ""
    )
    if wrapped_hl:
        if headline_duration is not None and headline_duration > 0:
            hl_end = float(headline_duration)
        elif clip_duration is not None and clip_duration > 0:
            hl_end = float(clip_duration)
        else:
            hl_end = max(last_event_end, 10.0)
        events.insert(
            0,
            f"Dialogue: 1,0:00:00.00,{_format_ass_time(hl_end)},Headline,,0,0,0,,{wrapped_hl}",
        )

    ass_content = header + "\n" + "\n".join(events) + "\n"
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(ass_content, encoding="utf-8")
    return ass_content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build ASS captions from word timestamps JSON.")
    parser.add_argument("words_json", help="Path to *_words.json file.")
    parser.add_argument("out_ass", help="Output .ass file path.")
    parser.add_argument("--preset", default="hormozi_yellow", help="Caption preset name.")
    parser.add_argument("--headline", default=None, help="Optional top headline text.")
    parser.add_argument("--headline-duration", type=float, default=None, help="Headline display seconds.")
    parser.add_argument("--clip-duration", type=float, default=None, help="Total clip duration seconds.")
    parser.add_argument("--layout", default="center_crop", help="Target layout for headline positioning.")
    args = parser.parse_args(argv)

    payload = read_json(args.words_json)
    words = payload.get("words") if isinstance(payload, dict) else payload
    build_ass_from_words(
        words or [],
        preset_name=args.preset,
        output_path=Path(args.out_ass),
        headline=args.headline,
        headline_duration=args.headline_duration,
        clip_duration=args.clip_duration,
        layout=args.layout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
