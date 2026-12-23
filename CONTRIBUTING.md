# Zu PrintHub beitragen

Vielen Dank für dein Interesse an der Weiterentwicklung von PrintHub!

## Lokale Entwicklung

1. Repository klonen:
   ```bash
   git clone https://github.com/747elias/PrintHub.git
   cd PrintHub
   ```
2. Backend einrichten:
   ```bash
   cd backend
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   pytest
   ```
3. Frontend einrichten:
   ```bash
   cd frontend
   npm install
   npm run dev
   ```

## Qualitätsrichtlinien

- **Sprache:** Deutsche Benutzeroberfläche in Schweizer Schreibweise (kein scharfes S, immer `ss`).
- **Sicherheit:** Keine Zugangsdaten, Tokens oder Passwörter im Repository committen.
- **Tests:** Neue Backend-Funktionen mit `pytest` absichern, Frontend mit `npm run build` und `npx tsc --noEmit` prüfen.
- **Commits:** Aussagekräftige Commit-Nachrichten verwenden (z. B. `feat:`, `fix:`, `docs:`, `test:`, `chore:`).
