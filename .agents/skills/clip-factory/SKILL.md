---
name: clip-factory
description: >-
  Use this skill whenever the user shares a YouTube/stream/video URL or local video
  file and asks to find viral clips, render captioned 9:16 vertical Shorts or TikToks,
  run visual quality checks, or upload/prepare clips for YouTube Shorts and TikTok.
---

# Clip Factory (Multi-Agent Video Clipping & Publishing)

Orchestrate the CPU-friendly 5-stage clipping and publishing pipeline in
the active workspace root.

> [!IMPORTANT]
> **Windows Sandbox Rules:**
> - Always invoke Python via `.venv\Scripts\python.exe` with single, unchained commands.
> - Use `BypassSandbox: true` ONLY for commands that require network access (remote `ingest`,
>   remote `cut_and_transcribe`, first-time `faster-whisper` model download, `youtube` upload)
>   or when writing outputs into workspace `jobs/` if Standard Sandbox Mode denies workspace writes.
> - **Safety default:** Always upload to YouTube with `--privacy private` unless the user
>   explicitly requests `unlisted` or `public` in their message.

---

## Stage 0 — First-Run Preferences Check (Once per PC)

Before starting Stage 1, check whether local per-user preferences exist (runs sandboxed):

```powershell
.venv\Scripts\python.exe -m pipeline.user_prefs --status
```

- **If `"configured": false`** (first run on a fresh PC / colleague setup):
  - Ask the 4 one-time onboarding questions via `ask_question`:
    1. **Wie oft & wann pro Tag posten?** Options: `(Recommended) 3x/Tag: 08:00, 12:00, 16:30`, `2x/Tag: 12:00, 18:00`, `4x/Tag: 08:00, 12:00, 16:00, 20:00`, `1x/Tag: 16:30`.
    2. **Welche Plattformen standardmäßig bespielen?** Options: `(Recommended) YouTube Shorts + TikTok einplanen`, `Nur YouTube Shorts einplanen`, `Nur TikTok einplanen`, `Erstmal nur lokal rendern (kein Upload)`.
    3. **Wie viele Clips pro Video & Upload-Freigabe?** Options: `(Recommended) Dynamisch nach Videolänge, direkt einplanen`, `Dynamisch nach Videolänge, vor Upload kurz fragen`, `Feste Anzahl (3 Clips), vor Upload kurz fragen`, `Feste Anzahl (5 Clips), direkt einplanen`.
    4. **Standard-Untertitelstil?** Options: `(Recommended) hormozi_yellow (Gelb/Weiß, fett)`, `neon_cyan (Cyan/Weiß, fett)`, `clean_white (Schlicht Weiß)`.
  - Save the answers locally to `secrets/user_prefs.json` (never shared via Git/ZIP):
    ```powershell
    .venv\Scripts\python.exe -m pipeline.user_prefs --save --schedule-times "08:00,12:00,16:30" --platforms "youtube,tiktok" --clip-count-mode dynamic --no-confirm-before-upload --caption-preset hormozi_yellow
    ```
    *(Pass `--fixed-clip-count <N>` when `--clip-count-mode fixed`, `--confirm-before-upload` if pre-upload confirmation was chosen, `--platforms none` for local-only, and `--dry-run` if the user only asked for a non-destructive check/preview.)*
- **If `"configured": true`**: skip the questions silently and apply `effective` settings (honoring any explicit override in the user's message, or re-running the questions if the user asks to change their defaults).

---

## Stage 1 — Audio/Transcript-First Ingest

Extract lightweight metadata, captions/transcript, and sample JPG frames without downloading
a full high-res video:

```powershell
.venv\Scripts\python.exe -m pipeline.ingest "<SOURCE_URL_OR_PATH>"
```

Optional flags: `--job-id <id>`, `--langs de,en`, `--whisper-model base`, `--frames 6`.

Outputs inside `jobs/<job_id>/`:
- `metadata.json`
- `transcript.json` and compact `transcript.txt`
- `sample_frames/frame_01.jpg` ...

---

## Stage 2 — Scout & Director (You + `read_file`)

1. Read `jobs/<job_id>/metadata.json` and `jobs/<job_id>/transcript.txt`.
2. Inspect `jobs/<job_id>/sample_frames/*.jpg` using `read_file` to identify the visual format:
   - Talking head / podcast / interview -> `face_track`
   - Gaming / stream with webcam corner -> `split_screen` (note approximate `cam_box` `[x, y, w, h]` if obvious)
   - High-motion / wide scene / meme / montage -> `blur_bg`
   - Already centered or simple framing -> `center_crop`
3. **Mine the full transcript with dynamic clip counts (or `fixed_clip_count` if configured in `user_prefs` — quality over filler):**
   - When `clip_count_mode` is `"fixed"` (and not overridden in the user prompt), aim for `fixed_clip_count` clips; otherwise size dynamically by source length:
   - Short video (`< 15 min`): typically **2–5** clips.
   - Medium video (`15–45 min`): typically **4–7** clips.
   - Long podcast / stream / interview (`45 min – 3h+`): typically **6–10+** clips if enough truly strong moments exist (never stop at 3 out of habit, and never pad with weak filler).
4. **Use dynamic Doomscroll-ready clip lengths (do not default to 40–50s):**
   - **Quick Punch / Doomscroll Hook (`10–25s`):** Instant reaction, sharp roast, absurd quote, sudden twist — cut tight on the punchline for high completion/rewatch rate.
   - **Mid-Length Bit (`25–40s`):** Compact banter or quick story beat.
   - **Story / Setup (`40–60s`):** ONLY when the setup is genuinely required for the payoff; never stretch a 15–20s moment to 45s.
   - Aim for roughly **40–50% snappy short clips (`10–28s`)** whenever the source material supports it, always with a strong hook in the first 1–2s and clean start/end boundaries.
5. Write a crisp **`headline`** (**4–8 words**, instant curiosity without clickbait) and default `caption_preset` (from `user_prefs` when set, else `hormozi_yellow`) for every clip in `jobs/<job_id>/plan.json` following [schemas.md](./references/schemas.md). Headlines render in the **same bold outlined font & accent style as the active subtitle preset** — use optional `*keyword*` markers to highlight key words in the preset accent color, or omit `*` to highlight the second line automatically.

---

## Stage 3 — Cut, Word-Timestamp Transcribe & Render

1. Download/cut ONLY the selected segments and extract word-level timestamps (`faster-whisper` `small`, `int8`, CPU):

```powershell
.venv\Scripts\python.exe -m pipeline.cut_and_transcribe --job-dir jobs/<job_id> --plan jobs/<job_id>/plan.json
```

2. Render each clip to 1080×1920 with burned-in `.ass` captions and `-14 LUFS` audio normalization.
   On a laptop CPU, run at most **2 render workers in parallel** (e.g. up to 2 `invoke_subagent` calls or sequential runs):

```powershell
.venv\Scripts\python.exe -m pipeline.render --job-dir jobs/<job_id> --clip-id clip_01
```

3. Generate 3-frame QA contact sheets (`15%`, `50%`, `85%`):

```powershell
.venv\Scripts\python.exe -m pipeline.qa_frames --job-dir jobs/<job_id>
```

---

## Stage 4 — Visual QA & Copywriter (Subagent-Friendly)

Can be delegated to a dedicated QA/Copywriter subagent:

1. Inspect every `jobs/<job_id>/clips/qa/<id>_sheet.jpg` via `read_file`.
   - Verify the subject/face is well-framed (nothing awkwardly cropped off).
   - Verify the top **bold outlined in-video headline** matches the subtitle font/accent style, has crisp stroke contrast, wraps cleanly across 1–2 balanced lines, and does NOT clip horizontally or overlap faces/foreground video.
   - Verify ASS spoken captions are clearly visible, crisp, and inside the Shorts/TikTok safe zone.
   - If a clip looks off, re-run `pipeline.render` for that `clip_id` with an adjusted `--layout`, `--cam-box`, `--headline`, or `--caption-preset`, then regenerate its QA sheet.
2. Write `jobs/<job_id>/copy.json` following [schemas.md](./references/schemas.md):
   - **YouTube Shorts:** clean, direct title (`<= 90` chars, `#Shorts`), concise description (1–2 lines context + source credit + hashtags), relevant tags.
   - **TikTok:** 1 dry, punchy line + 3–5 targeted hashtags.

### Anti-Cringe Copywriting Rules (Mandatory)
- **Tone:** Write short, dry, authentic lines like real German/English clip pages — zero marketing or AI hype.
- **No forced engagement-bait:** NEVER write begging CTAs or artificial questions (*„Was meinst du? Schreib’s in die Kommentare!“*, *„Wie hättest du reagiert?“*, *„Stimmst du zu?“*).
- **No corny filler phrases:** NEVER use *„Level 1000“*, *„Spannung pur“*, *„bringt es auf den Punkt“*, *„Einer der lustigsten Momente“*, or excessive punctuation (`?!`, `!!!`).
- **Emoji discipline:** Use **0–1 emoji max** (prefer 0 emojis unless genuinely fitting).

---

## Stage 5 — Publisher (YouTube Private + TikTok Ready-to-Post)

- Respect `platforms` and `confirm_before_upload` from `user_prefs` (unless overridden in chat): only publish to the configured platforms (skip uploads if `[]`), and ask for a quick confirmation with clip titles + planned slots first whenever `confirm_before_upload` is `true`.

1. Always generate the TikTok Ready-to-Post package and `SUMMARY.md`:

```powershell
.venv\Scripts\python.exe -m pipeline.publishers.tiktok_pack --job-dir jobs/<job_id>
```

2. Publish & Schedule on YouTube Shorts (`pipeline.publishers.youtube_browser` — recommended zero-API workflow):
   - Uses the shared persistent Chrome/Edge profile (`secrets/browser_profile/`, initialized via `scripts/browser_login.bat`), matches the `presets/publish.json` cadence (`08:00,12:00,16:30`), checks `jobs/*/publish_results.json` to avoid YouTube slot collisions, enforces the 5-point pre-click guard (`"Zeitplan"`/`"Schedule"` only), and exits cleanly with code **`3`** if YouTube's 24h channel upload limit is reached (`BypassSandbox: true`):

```powershell
.venv\Scripts\python.exe -u -m pipeline.publishers.youtube_browser --job-dir jobs/<job_id> --action schedule
```

   - **Optional YouTube Data API v3 fallback (`pipeline.publishers.youtube`):** If `secrets/youtube_client_secret.json` exists and the user asks for API upload, run `.venv\Scripts\python.exe -m pipeline.publishers.youtube --job-dir jobs/<job_id> --privacy private` (`BypassSandbox: true`, defaults to `private`, exits code `3` on `quotaExceeded`/`uploadLimitExceeded`). If missing, point the user to [YOUTUBE_OAUTH_SETUP.md](../../../docs/YOUTUBE_OAUTH_SETUP.md).
   - Always re-run `pipeline.publishers.tiktok_pack` afterwards so `SUMMARY.md` lists both YouTube and TikTok statuses/timestamps cleanly.

3. Push to TikTok (Content Posting API v2 — if `secrets/tiktok_client_secret.json` exists):
   - Default strictly to `--mode inbox` (pushes `.mp4` drafts to the creator's TikTok app Inbox without requiring app review or a private account) or `--mode direct --privacy SELF_ONLY` unless the user explicitly asks otherwise (`BypassSandbox: true`):

```powershell
.venv\Scripts\python.exe -u -m pipeline.publishers.tiktok_api --job-dir jobs/<job_id> --mode inbox
```

   - Saves each clip immediately in `publish_results.json`, skips already-uploaded clips on re-runs, and exits cleanly with code **`3`** if TikTok's pending-share or rate limit is reached. Re-run `pipeline.publishers.tiktok_pack` afterwards so `SUMMARY.md` shows both YouTube and TikTok API statuses.

4. Schedule TikTok Studio uploads via visible browser (`pipeline.publishers.tiktok_browser` — recommended browser workflow when TikTok API is unused/unauthenticated):
   - Uses persistent visible Chrome/Edge profile (`secrets/browser_profile/`, falling back cleanly to `secrets/tiktok_browser_profile/` if present) initialized via `scripts/browser_login.bat`; never uses headless evasion and pauses cleanly if a login/CAPTCHA screen appears.
   - Default `--action schedule` reads cadence & defaults from `presets/publish.json` (`08:00,12:00,16:30`), selects TikTok Studio's `Zeitplan`, assigns non-overlapping 5-minute-aligned slots while checking all `jobs/*/publish_results.json` to avoid slot collisions across jobs, and enforces a strict 5-point pre-click verification (radio checked, exact date, exact time, no CAPTCHA, button label strictly `"Planen"`/`"Schedule"`) before submitting:

```powershell
.venv\Scripts\python.exe -u -m pipeline.publishers.tiktok_browser --job-dir jobs/<job_id> --action schedule
```

   - Requires `BypassSandbox: true` so Chrome/Edge launches with network and profile access. Also supports `--action draft` / `--action prepare`, `--schedule-times`, `--schedule-start`, `--schedule-at`, `--profile-dir`, and `--privacy public|private`. Re-run `pipeline.publishers.tiktok_pack` afterwards so `SUMMARY.md` lists scheduled timestamps.

5. Report back to the user with links to `jobs/<job_id>/ready_to_post/SUMMARY.md`, rendered clip paths, YouTube Studio links (if uploaded), TikTok Schedule/Draft/API status, and TikTok copy-paste captions.
