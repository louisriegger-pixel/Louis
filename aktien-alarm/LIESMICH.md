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
2. Unter **Wann prüfen?** wählen: *regelmäßig alle … Minuten* oder *einmal täglich um …* (z. B. 10:00), wahlweise nur Mo–Fr.
3. Oben die **ISIN** eingeben → *Suchen* → Börsenplatz wählen → ankreuzen, wann Sie eine E-Mail möchten → **Benachrichtigen**:
   - der Kurs fällt unter einen festen **Grenzkurs**
   - ein neues **100-Tage-Tief**, **200-Tage-Tief**, **1-Jahres-Tief** oder **2-Jahres-Tief** ist erreicht
   (mehrere Häkchen gleichzeitig möglich – jedes wird ein eigener Alarm)

Das Programm prüft die Kurse dann automatisch. Fällt ein Kurs unter die
Grenze, kommt **eine** E-Mail und der Alarm steht auf „ausgelöst“. Mit *Wieder scharf schalten*
wird er erneut aktiv.

## Gut zu wissen

- **Das Fenster muss offen bleiben** und der Computer an sein – nur dann wird geprüft.
  Den Browser dürfen Sie schließen; die Oberfläche ist jederzeit wieder unter http://localhost:8765 erreichbar.
- Bei „einmal täglich“: War der Computer um die Uhrzeit aus, wird die Prüfung beim nächsten Start am selben Tag nachgeholt.
  Kurseinbrüche zwischen zwei Prüfungen bemerkt das Programm nicht – dafür „regelmäßig“ wählen.
- **Kursquelle:** onvista (findet Aktien, ETFs und Fonds direkt per ISIN, alle Börsenplätze).
  Voreingestellt ist **Tradegate** (8–22 Uhr, praktisch live); Xetra-Kurse sind dort ca. 15 Min. verzögert.
  Findet onvista nichts, wird automatisch Yahoo Finance verwendet.
- **Tief-Alarme:** Das Tief wird bei jeder Prüfung aus den Tagestiefs der Vergangenheit berechnet (der heutige Tag
  zählt nicht mit). 100/200 Tage sind Handelstage. Der Kursverlauf kommt von Yahoo Finance (bei deutschen
  Börsenplätzen der Xetra-Verlauf), weil onvista den Verlauf nicht für Programme freigibt.
- Der Grenzkurs gilt in der Währung des gewählten Börsenplatzes (deutsche Börsen = EUR, NASDAQ = USD).
- Alle Daten (auch das App-Passwort) liegen nur lokal in `daten.json` in diesem Ordner.
  Diese Datei nicht weitergeben. Das App-Passwort kann bei Google jederzeit gelöscht werden.
