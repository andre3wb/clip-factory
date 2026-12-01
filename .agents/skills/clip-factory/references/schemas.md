# Clip Factory JSON Schemas

## 1. `plan.json` (Scout & Director Output)

Saved to `jobs/<job_id>/plan.json`.

```json
{
  "job_id": "dQw4w9WgXcQ",
  "clips": [
    {
      "id": "clip_01",
      "start": 124.5,
      "end": 168.0,
      "layout": "face_track",
      "caption_preset": "hormozi_yellow",
      "headline": "Deshalb bricht der *Talk* hier ab",
      "headline_duration": null,
      "cam_box": null,
      "hook": "Direkter Konflikt-Einstieg bei 02:04",
      "notes": "Saubere Pointe bei 02:48 ohne Cut mitten im Satz."
    },
    {
      "id": "clip_02",
      "start": 512.0,
      "end": 554.5,
      "layout": "split_screen",
      "caption_preset": "neon_cyan",
      "headline": "Clutch entscheidet das *komplette Match*",
      "headline_duration": null,
      "cam_box": [0.70, 0.02, 0.28, 0.36],
      "hook": "Reaktion nach dem letzten Kill",
      "notes": "Webcam oben rechts aus Sample-Frames erkannt."
    }
  ]
}
```

### Fields
- `id` (string, required): Unique clip ID (`clip_01`, `clip_02`, ...).
- `start` / `end` (float, required): Source timestamps in seconds (`10–60s` total; mix `10–25s` punchy Doomscroll hooks and `25–40s` bits with `40–60s` only when setup is genuinely required for the payoff).
- `layout` (string, required): One of `face_track`, `split_screen`, `blur_bg`, `center_crop`.
- `caption_preset` (string, required): One of `hormozi_yellow`, `neon_cyan`, `clean_white` (from `presets/captions.json`).
- `headline` (string, required): Short **4–8 word** in-video hook rendered in the **same bold outlined font & accent style as the active subtitle preset** so viewers immediately stop scrolling (no clickbait or hype fluff). Wrap optional focus words in `*asterisks*` (e.g. `Deshalb bricht der *Talk* ab`) to highlight them in the preset accent color, or omit asterisks to highlight the second line automatically.
- `headline_duration` (float or `null`, optional): Seconds to show the headline (`null` shows it for the full clip duration).
- `cam_box` (`[x, y, w, h]` or `null`): Normalized webcam box fractions `[0..1]` used only for `split_screen` (if `null`, `face_track.detect_webcam_box` auto-estimates it).
- `hook` / `notes` (string): Scout reasoning and hook summary.

---

## 2. `copy.json` (Copywriter Output)

Saved to `jobs/<job_id>/copy.json`.

```json
{
  "job_id": "dQw4w9WgXcQ",
  "clips": [
    {
      "id": "clip_01",
      "youtube": {
        "title": "Deshalb bricht der Talk genau hier ab #Shorts",
        "description": "Ausschnitt aus dem Gespräch.\n\n#Shorts #Podcast #Talk",
        "tags": ["Shorts", "Podcast", "Talk"],
        "category_id": "22"
      },
      "tiktok": {
        "caption": "Man merkt sofort, wann die Stimmung im Raum kippt.",
        "hashtags": ["podcastde", "talk", "realtalk"]
      }
    }
  ]
}
```

### Limits & Rules
- `youtube.title`: max **100 characters** (aim `<= 90`), clean and direct, include `#Shorts` (or ensure `#Shorts` is in `description`).
- `youtube.description`: max **5000 characters**, 1–2 dry lines of context + source credit + hashtags.
- `youtube.category_id`: `"22"` (People & Blogs), `"20"` (Gaming), `"24"` (Entertainment), `"28"` (Science & Tech).
- `tiktok.caption` + `tiktok.hashtags`: combined max **2200 characters**; keep to 1 dry, natural sentence + 3–5 targeted hashtags (0–1 emoji max, no engagement-bait questions).
