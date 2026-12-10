# Aktien-Alarm

Schickt Ihnen eine E-Mail, sobald eine Aktie unter einen von Ihnen festgelegten Kurs fällt.

## Einmalig einrichten

1. **Python installieren** (falls noch nicht vorhanden): https://www.python.org/downloads/
   Unter Windows beim Installieren das Häkchen **„Add python.exe to PATH“** setzen.
2. **Gmail-App-Passwort erstellen** (Google lässt Programme nicht mit dem normalen Passwort senden):
   - Im Google-Konto die *Bestätigung in zwei Schritten* einschalten.
   - https://myaccount.google.com/apppasswords öffnen, Name „Aktien-Alarm“ eingeben, die 16 Zeichen kopieren.

## Starten

- **Windows:** Doppelklick auf `start-windows.bat`
- **Mac:** Doppelklick auf `start-mac.command` (beim ersten Mal: Rechtsklick → Öffnen)
- oder im Terminal: `python3 aktien_alarm.py`

Der Browser öffnet sich mit http://localhost:8765.

1. Unter **E-Mail-Einstellungen** Ihre Adresse und das App-Passwort eintragen → *Speichern* → *Test-E-Mail senden*.
2. Oben die **ISIN** eingeben → *Suchen* → Börse wählen → Grenzkurs eingeben → **Benachrichtigen**.

Das Programm prüft die Kurse automatisch (Standard: alle 15 Minuten). Fällt ein Kurs unter die
Grenze, kommt **eine** E-Mail und der Alarm steht auf „ausgelöst“. Mit *Wieder scharf schalten*
wird er erneut aktiv.

## Gut zu wissen

- **Das Fenster muss offen bleiben** und der Computer an sein – nur dann wird geprüft.
  Den Browser dürfen Sie schließen; die Oberfläche ist jederzeit wieder unter http://localhost:8765 erreichbar.
- Kurse kommen kostenlos von Yahoo Finance und sind je nach Börse bis zu ca. 15 Minuten verzögert.
- Der Grenzkurs gilt in der Währung des gewählten Handelsplatzes (z. B. Xetra = EUR, NASDAQ = USD).
- Alle Daten (auch das App-Passwort) liegen nur lokal in `daten.json` in diesem Ordner.
  Diese Datei nicht weitergeben. Das App-Passwort kann bei Google jederzeit gelöscht werden.
