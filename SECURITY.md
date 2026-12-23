# Sicherheitsrichtlinie (Security Policy)

## Unterstützte Versionen

| Version | Unterstützt |
| ------- | ----------- |
| 1.x     | Ja          |

## Sicherheitsarchitektur

PrintHub wurde für den selbst gehosteten Betrieb in einem privaten Heimnetzwerk entwickelt, folgt jedoch professionellen Sicherheitsgrundsätzen:

- **Passwörter:** Speicherung ausschliesslich mit Argon2id.
- **Sitzungen:** Signierte HTTP-only-Cookies (`SameSite=Lax`, optional `Secure` für HTTPS-Betrieb) sowie serverseitig gespeicherte Sitzungstoken zur sofortigen Widerrufbarkeit.
- **CSRF-Schutz:** Double-Submit-CSRF-Token für alle schreibenden REST-Anfragen.
- **Verschlüsselung:** Drucker-Access-Codes, MakerWorld-Sitzungsdaten und optionale GitHub-Tokens werden mit einem persistenten Verschlüsselungsschlüssel (Fernet / AES-128-CBC + HMAC-SHA256) in der Datenbank gespeichert und niemals an den Browser oder normale Benutzer ausgeliefert.
- **Bambu Studio:** Der Container `lscr.io/linuxserver/bambustudio` bietet ein GUI-Terminal und darf niemals ungeschützt im Netzwerk stehen. PrintHub leitet den Zugriff ausschliesslich über Nginx mit `auth_request`-Prüfung einer gültigen Administrator-Sitzung weiter.
- **SSRF- & Dateischutz:** MakerWorld-Imports validieren Hostnamen strikt gegen eine Allowlist und blockieren private/lokale IP-Bereiche. Hochgeladene oder heruntergeladene 3MF-Dateien werden als nicht vertrauenswürdige ZIP-Archive behandelt (Grössenlimit, Zip-Bomb-Schutz, Path-Traversal-Prüfung).
- **Update-System:** Die Webanwendung erhält keinen direkten Zugriff auf den Docker-Socket. Updates werden über einen separaten, token-gesicherten Updater-Dienst ausgeführt, der ausschliesslich versionierte Images aus konfigurierten Quellen zulässt.
- **Ersteinrichtung:** Der erste Administratoraccount kann nur einmalig mit einem lokal erzeugten Setup-Code erstellt werden.

## Sicherheitslücke melden

Bitte melde Sicherheitslücken vertraulich über ein privates GitHub Security Advisory im Repository `747elias/PrintHub` und veröffentliche keine sensiblen Details in öffentlichen Issues.

## Wichtige Betriebshinweise

- Betreibe PrintHub nicht ungeschützt direkt im öffentlichen Internet. Nutze einen Reverse Proxy mit HTTPS (z. B. Caddy, Traefik, Nginx Proxy Manager) oder ein privates VPN (z. B. WireGuard, Tailscale).
- Sichere den Schlüssel `/data/.secrets` (oder die Umgebungsvariable `PRINTHUB_ENCRYPTION_KEY`) zusammen mit deinen Backups, da verschlüsselte Zugangsdaten sonst nach einer Wiederherstellung nicht entschlüsselt werden können.
