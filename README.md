# Clip Factory (YouTube Shorts & TikTok Automation)

Modulare, CPU-freundliche Pipeline + Antigravity-Skill (`clip-factory`), die aus langen Videos oder Links fertige **9:16-Clips (1080×1920)** mit dynamischen Untertiteln und Bold-Headlines erstellt, visuell per Kontaktbogen prüft und für **TikTok** & **YouTube Shorts** vorbereitet oder zeitgesteuert einplant.

## 3-Schritte-Setup für neue PCs / Kollegen

Keine Google-Cloud- oder TikTok-Developer-Apps nötig:

1. **`scripts\setup.bat` per Doppelklick ausführen**
   - Erstellt automatisch `.venv`, installiert alle Python-Pakete aus `requirements.txt`, lädt bei Bedarf `ffmpeg.exe` + `ffprobe.exe` nach `tools\ffmpeg\bin\` und prüft Chrome/Edge sowie die Paketimporte.
2. **`scripts\browser_login.bat` einmalig ausführen**
   - Öffnet deinen normalen Browser mit dem lokalen Clip-Factory-Profil (`secrets\browser_profile\`).
   - Einmal bei **YouTube Studio** und **TikTok Studio** einloggen und das Browser-Fenster danach schließen.
3. **Ordner in Antigravity öffnen & Video-Link schicken**
   - Antigravity erkennt `.agents/skills/clip-factory/` automatisch – einfach YouTube-URL oder Videodatei schicken.
   - Beim **allerersten Chat auf einem neuen PC** fragt der Skill einmalig deine Standard-Zeiten, Zielplattformen (`YouTube` / `TikTok` / nur lokal), Clip-Menge und Untertitelstil ab und speichert sie lokal in `secrets\user_prefs.json` (nicht im Git-/ZIP-Export).

## Konfiguration (`presets/`)

- **[presets/publish.json](presets/publish.json)** – Standard-Uhrzeiten für die automatische Zeitplanung (`"schedule_times": ["08:00", "12:00", "16:30"]`), Vorlaufzeit (`min_lead_minutes`), Standard-Aktion, Sichtbarkeit und Pause zwischen Clips.
- **[presets/captions.json](presets/captions.json)** – Untertitel- und Headline-Stile (`hormozi_yellow`, `neon_cyan`, `clean_white`).

## Projektstruktur

- `.agents/skills/clip-factory/` – Portabler Antigravity-Skill & JSON-Schemas
- `pipeline/` – Python-CLI-Module (`ingest.py`, `cut_and_transcribe.py`, `captions.py`, `face_track.py`, `render.py`, `qa_frames.py`)
- `pipeline/publishers/` – `browser_common.py`, `youtube_browser.py` (Studio-Zeitplaner), `tiktok_browser.py` (Zeitplan-Scheduler), `tiktok_pack.py`, `youtube.py`, `tiktok_api.py`
- `scripts/` – `setup.bat` / `setup.ps1`, `browser_login.bat`, `export_clean.ps1`, `smoke_test.py`
- `docs/YOUTUBE_OAUTH_SETUP.md` – Optionales API-Setup für YouTube Data API v3
- `jobs/` & `secrets/` – Rein lokale Arbeitsdaten/Logins (über `.gitignore` ausgeschlossen)

## Sauber mit Kollegen teilen

> **Wichtig:** Niemals die Ordner `secrets/` (deine Browser-Cookies/OAuth-Tokens) oder `jobs/` (große Videodateien) mit verschicken!

- **Per Git:** `.gitignore` schließt `.venv/`, `tools/`, `.cache/`, `jobs/`, `secrets/` und `*.zip` automatisch aus.
- **Per sauberem ZIP-Export:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\export_clean.ps1
  ```
  Erstellt eine geprüfte `clip-factory-share.zip` ausschließlich aus den Code-, Preset-, Skill- und Skript-Ordnern und bricht mit Fehler ab, falls jemals private Daten erkannt werden.
