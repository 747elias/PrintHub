# Changelog

Alle wesentlichen Änderungen an PrintHub werden in dieser Datei dokumentiert.
Das Format basiert auf [Keep a Changelog](https://keepachangelog.com/de/1.1.0/),
und dieses Projekt folgt [Semantic Versioning](https://semver.org/lang/de/).

## [1.0.0] - 2026-12-23

### Hinzugefügt
- Vollständige selbst gehostete 3D-Druck-Verwaltungsplattform mit FastAPI, React, TypeScript, Tailwind CSS, PostgreSQL, Nginx und Docker Compose.
- Geschützter 7-stufiger Setup-Wizard mit einmaligem lokalem Setup-Code.
- Rollenbasierte Zugriffskontrolle (Administrator und Benutzer) mit serverseitiger Durchsetzung, Argon2id-Passwort-Hashing, HTTP-only-Cookies, CSRF-Schutz und Rate-Limiting.
- Schweizer Lokalisierung (kein scharfes S, CHF, Europe/Zurich, TT.MM.JJJJ, 24-Stunden-Format).
- Modernes Dashboard (Dark Mode als Standard, optionaler Light Mode) mit Echtzeit-Kennzahlen, dynamischen Druckerkarten, WebSocket-Live-Updates, Warteschlange und Warnungen.
- Bambu-Lab-LAN-Integration (P2S Combo mit AMS, A1 und weitere Modelle) über verschlüsseltes MQTT (Port 8883) sowie einzelner zentraler Kamera-Proxy (Port 6000 JPEG für A1/P1, Port 322 RTSPS via FFmpeg für P2S/X1/H2).
- MakerWorld-URL-Import mit SSRF-Schutz, Caching, automatischer Vorauswahl von Profil/Platte/Filament, transparentem Fallback und administrativem 3MF-Import.
- Reine Materialkostenberechnung in CHF (inkl. Mehrfarbendruck, Support-/Spülmaterial ohne Doppelzählung und gespeicherter Kilopreis-Momentaufnahme).
- Nachvollziehbarer heuristischer Erfolgs-Score (0–100) mit bayesscher Bewertungsgewichtung, Datengrundlagenanzeige und eigener Druckerfahrung.
- Zentrale Druckauftragsverwaltung mit automatischen Nummern (`PH-0001`), Statusverlauf, Lese-Markierung, internen Admin-Notizen sowie Karten- und Tabellenansicht.
- Druckplanung mit Kalender-, Tages-, Wochen- und Warteschlangenansicht, Drag-and-Drop, Überschneidungserkennung und Wunschterminwarnungen.
- Bambu Studio als separater, ausschliesslich für Administratoren über Nginx `auth_request` zugänglicher Docker-Container mit gemeinsamem Modellordner.
- Automatische Druckerkennung und zustandsbasierte Auftragszuordnung (inkl. Mehrfachplatten, Wiederholungen, unbekannter externer Drucke und Idempotenzschutz).
- Filament-Hub mit Spulenverwaltung, AMS-Slot-Zuordnung, Produktbildern, Verfügbarkeitsprüfung, Reservierungen, automatischem Bestandsabzug und vollständigem Transaktionsprotokoll.
- Echte Statistik-Auswertung mit flexiblen Zeitfiltern.
- Backup- und Wiederherstellungsverwaltung mit Verschlüsselung sensibler Daten und Integritätsprüfung.
- Sicheres Update-System über die Weboberfläche mit separatem Updater-Sidecar, GitHub-Release-Prüfung, Vorab-Backup, Healthchecks und Rollback-Unterstützung.
- Automatisches Installationsskript (`install.sh`), manuelle Docker-Compose- und ZIP-Installation.
- Automatisierte Tests (Backend pytest, Druckersimulator, Frontend Build/Unit-Tests) und GitHub Actions CI/CD-Workflows.
