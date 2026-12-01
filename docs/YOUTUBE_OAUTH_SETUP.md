# YouTube OAuth Setup (für automatische `private` Uploads)

Mit dieser einmaligen Einrichtung kann der Publisher-Agent fertige Clips direkt als **Private Shorts** in dein YouTube Studio hochladen (inkl. Titel, Beschreibung, `#Shorts`-Tag und Hashtags).

---

## Schritt-für-Schritt-Anleitung

1. **Google Cloud Projekt anlegen**
   - Öffne [console.cloud.google.com](https://console.cloud.google.com/).
   - Erstelle oben links ein neues Projekt (z. B. `clip-factory`).

2. **YouTube Data API v3 aktivieren**
   - Gehe zu **APIs & Dienste → Bibliothek** (*Library*).
   - Suche nach **YouTube Data API v3** und klicke auf **Aktivieren**.

3. **OAuth-Zustimmungsbildschirm konfigurieren**
   - Gehe zu **Google Auth Platform / OAuth-Zustimmungsbildschirm** (*OAuth consent screen*).
   - Wähle **Extern** (*External*) und vergib einen App-Namen (z. B. `Clip Factory Local`).
   - Trage deine E-Mail-Adresse bei Support- und Entwicklerkontakt ein.
   - **Wichtig:** Füge unter **Zielgruppe / Testnutzer** (*Test users*) die Google/YouTube-E-Mail-Adresse hinzu, auf deren Kanal hochgeladen werden soll (solange die App im Testmodus bleibt, können sich nur eingetragene Testnutzer anmelden).

4. **Desktop-OAuth-Client erstellen**
   - Gehe zu **Clients → Client erstellen** (*Credentials → Create Credentials → OAuth client ID*).
   - Wähle als Anwendungstyp **Desktop-App** (*Desktop app*).
   - Lade nach dem Erstellen die **JSON-Datei** herunter.

5. **Datei im Projekt speichern**
   - Erstelle (falls noch nicht vorhanden) den Ordner `secrets/` im Projektstamm.
   - Speichere die heruntergeladene Datei exakt unter:
     ```text
     secrets/youtube_client_secret.json
     ```
   - Der Ordner `secrets/` steht in `.gitignore` und wird nicht getrackt.

6. **Erster Login**
   - Beim ersten echten Upload (ohne `--dry-run`) öffnet sich automatisch ein Browserfenster zur Google-Anmeldung.
   - Bestätige die Berechtigung für deinen YouTube-Kanal.
   - Danach wird ein Refresh-Token lokal unter `secrets/youtube_token.json` gespeichert, sodass künftige Uploads ohne erneuten Browser-Login laufen.

---

## Hinweise zu `private` vs. `public`

- **Standard ist immer `private`:** Ungeprüfte Google-Cloud-Projekte unterliegen den YouTube API-Audit-Richtlinien (Uploads neuer/unverifizierter Apps bleiben privat). Im YouTube Studio liegen die Clips fertig betitelt bereit und du klickst dort nur noch auf „Veröffentlichen“.
- **Zeitplanung (`--publish-at`):** Auch beim geplanten Veröffentlichen verlangt die YouTube API beim Upload zwingend `privacyStatus = "private"`.
- **Vollautomatisch `public`:** Wenn du später direkt öffentlich posten willst, musst du in der Google Cloud Console einmalig das kostenlose **YouTube API Services – Audit and Quota Extension Form** durchlaufen.
